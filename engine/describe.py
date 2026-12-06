"""Pictures from a description: the first half of "describe it, get a model".

A typed description becomes one picture of the thing as a solid object seen from a front three-quarter
angle, which is the kind of picture the 3D step is best at. The picture is made by Qwen-Image (Apache 2.0)
running in stable-diffusion.cpp's server (`sd-server`), a separate program with its own memory.

The picture model and the 3D models never share the graphics card: each is a process of its own, and one is
gone before the other starts. That is why this file imports no torch, and why `Painter.stop()` waits for
`sd-server` to exit.

`img2mesh --picture-serve` (what the omamesh app uses) takes JSON lines on stdin and answers on stdout:

  in:  {"cmd": "picture", "id": "1", "prompt": "a red fishing boat", "seed": 7, "out": "/abs/dir", "count": 4,
        "refs": ["/abs/ref1.png"]}
       ("count" pictures to choose from, each a different take: seed, seed + 1, ...; 1 if left out;
        "refs" optional reference images, up to 4: when present, uses Qwen-Image-Edit-2511 instead of text-only Qwen-Image)
       {"cmd": "change", "id": "2", "image": "/abs/dir/a-red-fishing-boat-7.png", "seed": 7, "out": "/abs/dir",
        "instructions": ["make the hull blue", "remove the mast"]}
       ("image" is the picture as first drawn; ALL the changes asked for so far are given each time)
       {"cmd": "cancel", "id": "1"}
       {"cmd": "quit"}
  out: {"event": "loading"} {"event": "ready"}
       {"event": "progress", "id": "1", "stage": "Drawing", "step": 3, "total": 8}
       {"event": "picture", "id": "1", "image": "/abs/dir/a-red-fishing-boat-7.png", "seconds": 26.1,
        "index": 0, "count": 4}   (one for each picture, as it is finished)
       {"event": "error", "id": "1", "message": "..."}  {"event": "cancelled", "id": "1"}
       {"event": "fatal", "message": "..."}
"""
import base64
import ctypes
import hashlib
import io
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("IMG2MESH_HOME") or Path(__file__).resolve().parent)
FOLDER = ROOT / "picture"

# What the two picture models are made of: (repo, file in it). The first draws a picture from words; the
# second changes a picture as it is told to. They share the part that reads the words and the part that
# turns the result into pixels. ~18 GB for drawing, ~14 GB more for changing.
MODEL = ("QuantStack/Qwen-Image-GGUF", "Qwen_Image-Q4_K_M.gguf")
VAE = ("Comfy-Org/Qwen-Image_ComfyUI", "split_files/vae/qwen_image_vae.safetensors")
READER = ("mradermacher/Qwen2.5-VL-7B-Instruct-GGUF", "Qwen2.5-VL-7B-Instruct.Q4_K_M.gguf")
# Eight steps where the model alone needs forty.
QUICK = ("lightx2v/Qwen-Image-Lightning", "Qwen-Image-Lightning-8steps-V2.0-bf16.safetensors")
CHANGER = ("unsloth/Qwen-Image-Edit-2511-GGUF", "qwen-image-edit-2511-Q4_K_M.gguf")
EYES = ("mradermacher/Qwen2.5-VL-7B-Instruct-GGUF", "Qwen2.5-VL-7B-Instruct.mmproj-f16.gguf")   # it has to see the picture
CHANGE_QUICK = ("lightx2v/Qwen-Image-Edit-2511-Lightning", "Qwen-Image-Edit-2511-Lightning-8steps-V1.0-bf16.safetensors")
FILES = {"draw": [MODEL, VAE, READER, QUICK], "change": [CHANGER, VAE, READER, EYES, CHANGE_QUICK]}
STEPS = 8
SIZE = 1024
MAX_REFS = 4

# Added to every change asked for: only what was asked for is to change. (Asked to "remove the depth of
# field", the model once took the liberty of adding a second rotor.)
KEEP = "Keep everything else exactly the same and in sharp focus. Add nothing that was not asked for."

# Added to every description. The 3D step wants ONE solid subject, all of it in view, seen from a corner so
# three of its sides show, on a background that cuts away cleanly, and sharp all over. Left to itself the
# picture model likes a photographer's shallow focus (a helicopter's tail and rotor tips melt into blur) and
# spinning parts smeared by motion, and the 3D step builds the blur as if it were the thing's shape.
# The model draws what it reads, "no" or not: asking for "no depth of field, no motion blur" got MORE of both,
# and "parked and switched off" made it draw a parked car underneath a unicorn!
# So nothing unwanted or vehicle-specific is named here: an isometric orthographic camera has no shallow focus,
# "completely still" stops moving parts without implying a car, and "realistic" avoids a toy look.
FRAMING = ("Realistic, highly detailed 3D render of this single subject, completely still, "
           "in an isometric orthographic view from the front-left and slightly above. The whole "
           "subject is inside the frame with clear space on every side, every part drawn with equally crisp "
           "edges from front to back, uniform flat lighting. The picture is filled edge to edge by a flat "
           "plain light grey background, no ground, no shadow, no text.")
# Shorter, edit-aware framing for reference-image prompts (drops "true to the real thing" so Qwen-Image-Edit
# does not copy unwanted parts like weapons or landing gear out of the reference image).
REF_FRAMING = ("Clean, realistic, sharply focused 3D render of this single subject, completely still, "
               "in a front-left three-quarter isometric view with the whole subject in frame and clear space "
               "on every side, uniform flat lighting, on a flat plain light grey background, no ground, "
               "no shadow.")
_RETRACT_GEAR = re.compile(
    r"\b(wheels? up|gear up|retracted|(?:no|without|remove(?:\s+the)?)\s+(?:wheels?|landing\s+gear|undercarriage))\b",
    re.I,
)
_OMIT = re.compile(
    r"\b(?:no|without)\s+([a-z0-9][a-z0-9\s/-]{0,40}?)(?=\s*(?:,|\.|;|\band\b|\bno\b|\bwithout\b|$))",
    re.I,
)
_SKIP_OMIT = re.compile(r"\b(blur|depth of field|dof|shadow|ground|background|text)\b", re.I)


def _ref_prompt(text):
    """Build an edit-friendly prompt when reference images are attached.

    At cfg 1 (8-step Lightning), Qwen-Image-Edit often ignores passive 'no X' / 'without X' phrases and
    keeps X from the reference. Turning them into explicit 'Remove all ...' instructions makes it obey."""
    removals = []

    def take(match):
        item = match.group(1).strip(" ,.-")
        if not item or _SKIP_OMIT.search(item):
            return match.group(0)
        item = re.sub(r"\bor\b", "and", item, flags=re.I)
        removals.append(item)
        return ""

    base = _OMIT.sub(take, text)
    base = re.sub(r"\s*,\s*,+", ", ", base)
    base = re.sub(r"\s{2,}", " ", base).strip(" ,.-")
    parts = []
    if base:
        parts.append(f"{base}.")
    if removals:
        joined = removals[0] if len(removals) == 1 else ", ".join(removals[:-1]) + " and " + removals[-1]
        parts.append(f"Remove all {joined} completely so none remain.")
    if _RETRACT_GEAR.search(text):
        parts.append("Retract the landing gear completely so the underside is clean and smooth.")
    parts.append(REF_FRAMING)
    if removals or _RETRACT_GEAR.search(text):
        parts.append("Follow every removal and change requested above strictly.")
    return " ".join(parts)

# What the picture program is doing, in the words shown to the person waiting.
STAGES = {"conditioning": "Reading what was asked", "vae_decode": "Finishing the picture",
          "encoding": "Finishing the picture"}


# A changed picture is "speckled" when the parts that were plain have become this many times rougher (and
# rough in their own right); it is then drawn again, up to TRIES times in all.
SPECKLED = 3.0
TRIES = 3


class Cancelled(Exception):
    pass


class NotSetUp(Exception):
    pass


def _accelerator():
    """Which kind of graphics card the engine was set up for: "cuda" (NVIDIA) or "rocm" (AMD)."""
    told = ROOT / "accelerator"
    return told.read_text().strip() if told.exists() else "cuda"


def server_command():
    """The sd-server to run and what it needs in its environment: $OMAMESH_SD_SERVER, the engine's own build,
    or one on PATH. The engine keeps up to two builds: one made for NVIDIA cards (about twice as fast there,
    and it needs the engine's CUDA libraries), and one that draws through Vulkan on any card."""
    named = os.environ.get("OMAMESH_SD_SERVER")
    builds = [(named, {})]
    if _accelerator() == "cuda":
        builds.append((ROOT / "sdcpp" / "build-cuda" / "bin" / "sd-server",
                       {"LD_LIBRARY_PATH": f"{ROOT / 'env' / 'lib'}:{os.environ.get('LD_LIBRARY_PATH', '')}"}))
    builds += [(ROOT / "sdcpp" / "build" / "bin" / "sd-server", {}), (shutil.which("sd-server"), {})]
    for candidate, needs in builds:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(candidate), needs
    return None


def missing(kind="draw"):
    """What is not there yet for drawing ("draw") or changing ("change") pictures, in words; empty when ready."""
    gaps = []
    if not server_command():
        gaps.append("the picture program (sd-server)")
    if not all((FOLDER / name).is_file() for _, name in FILES[kind]):
        gaps.append("the model that changes pictures" if kind == "change" else "the picture model")
    return gaps


def download():
    """Fetch both picture models into the engine's folder; safe to re-run, it resumes."""
    from huggingface_hub import hf_hub_download

    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")  # Xet stalls on big files
    FOLDER.mkdir(parents=True, exist_ok=True)
    for repo, name in dict.fromkeys(FILES["draw"] + FILES["change"]):
        if (FOLDER / name).is_file():
            continue
        print(f"Downloading {name} from {repo}…", flush=True)
        hf_hub_download(repo, name, local_dir=FOLDER)
    print("The picture models are downloaded.", flush=True)


def file_name(prompt, seed):
    """A file name that says what the picture is of: the description's first words, then the seed."""
    words = re.findall(r"[a-z0-9]+", prompt.lower())[:6]
    return f"{'-'.join(words)[:48] or 'picture'}-{seed}.png"


class Painter:
    """The picture program with one of the two picture models in it: the one that draws from words, or the
    one that changes a picture. Asking for the other kind of work ends the program and starts it again with
    the other model: both do not fit on a graphics card together."""

    def __init__(self, log=None):
        self.process = None
        self.url = None
        self.kind = None
        self.log = log or (ROOT / "picture.log")

    def start(self, kind="draw"):
        if self.process and self.process.poll() is None and self.kind == kind:
            return
        self.stop()
        gaps = missing(kind)
        if gaps:
            raise NotSetUp(f"{'Changing a picture needs' if kind == 'change' else 'Pictures from a description need'}"
                           f" {' and '.join(gaps)}. Run omamesh-setup --pictures in a terminal.")
        with socket.socket() as probe:                            # any free port, this machine only
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        command, needs = server_command()
        models = ["--diffusion-model", str(FOLDER / MODEL[1])]
        if kind == "change":
            models = ["--diffusion-model", str(FOLDER / CHANGER[1]), "--llm_vision", str(FOLDER / EYES[1]),
                      "--model-args", "qwen_image_zero_cond_t=true"]
        self.process = subprocess.Popen(
            [command, "--listen-ip", "127.0.0.1", "--listen-port", str(port), *models,
             "--vae", str(FOLDER / VAE[1]), "--llm", str(FOLDER / READER[1]), "--lora-model-dir", str(FOLDER),
             "--cfg-scale", "1.0", "--steps", str(STEPS), "--sampling-method", "euler", "--flow-shift", "3"],
            cwd=FOLDER,                                           # the server looks for LoRA files from here
            preexec_fn=_die_with_parent, env={**os.environ, **needs},
            stdin=subprocess.DEVNULL, stdout=open(self.log, "w"), stderr=subprocess.STDOUT)
        self.kind = kind
        deadline = time.time() + 300
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError(f"The picture program stopped as it started. {self._last_words()}")
            try:
                with urllib.request.urlopen(f"{self.url}/sdcpp/v1/capabilities", timeout=2):
                    return
            except (urllib.error.URLError, OSError):
                time.sleep(0.5)
        self.stop()
        raise RuntimeError("The picture program did not come up in five minutes.")

    def _last_words(self):
        try:
            lines = [l for l in Path(self.log).read_text(errors="replace").splitlines() if l.strip()]
            return lines[-1][:200] if lines else ""
        except OSError:
            return ""

    def _call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data,
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=60) as answer:
            return json.loads(answer.read() or b"{}")

    def picture(self, prompt, seed, out_dir, on_step=None, cancelled=None, refs=None):
        """One picture of what `prompt` describes, saved in out_dir; returns its path.

        With `refs` (up to MAX_REFS image paths), runs Qwen-Image-Edit-2511 with those reference images so
        the prompt can refer to them (e.g. subject from image 1, paint from image 2); without `refs`, uses
        the faster text-only Qwen-Image model."""
        ref_paths = [Path(r) for r in (refs or []) if r and Path(r).is_file()][:MAX_REFS]
        text = prompt.strip().rstrip(".")
        path = Path(out_dir) / file_name(text, seed)
        if ref_paths:
            self.start("change")
            body = {"prompt": _ref_prompt(text),
                    "lora": [{"path": CHANGE_QUICK[1], "multiplier": 1.0}],
                    "ref_images": [_encode_ref(r) for r in ref_paths]}
        else:
            self.start("draw")
            body = {"prompt": f"{text}. {FRAMING}", "lora": [{"path": QUICK[1], "multiplier": 1.0}]}
        # About one picture in four comes with a border drawn round it, like a framed print (the price of
        # the isometric view), and the 3D step would build the border too. Such a picture is drawn again.
        for attempt in range(TRIES):
            doing = "Drawing" if attempt == 0 else "Drawing again (that one came with a border round it)"
            self._make(body, int(seed) + 7919 * attempt, path, doing, on_step, cancelled)
            if not framed(path):
                break
        return path

    def change(self, picture, instructions, seed, out_dir, on_step=None, cancelled=None):
        """`picture` with every one of `instructions` carried out on it, saved in out_dir; returns its path.

        All the instructions are given at once and to the picture as it was first drawn, however many times
        it has been changed since. A change made to an already changed picture carries the earlier change's
        small errors forward, and by the third the plain background is full of coloured specks."""
        self.start("change")
        picture = Path(picture)
        asked = " ".join(f"{i.strip().rstrip('.')}." for i in instructions if i.strip())
        mark = hashlib.sha1(asked.encode()).hexdigest()[:6]
        path = Path(out_dir) / f"{picture.stem}-change{len(instructions)}-{mark}.png"
        body = {"prompt": f"{asked} {KEEP}", "lora": [{"path": CHANGE_QUICK[1], "multiplier": 1.0}],
                "ref_images": [base64.b64encode(picture.read_bytes()).decode()]}
        # Never the seed the picture itself was drawn with: starting the change from the very noise the
        # picture came out of fills its plain background with coloured specks. Other seeds do it now and
        # then too, so a speckled result is drawn again, and the cleanest of the tries is kept.
        best = None
        for attempt in range(TRIES):
            trial = path if attempt == 0 else path.with_name(f".{path.stem}-try{attempt}.png")
            doing = "Changing" if attempt == 0 else "Changing again (that one came out speckled)"
            self._make(body, int(seed) + 7919 * (attempt + 1), trial, doing, on_step, cancelled)
            specks = speckle(picture, trial)
            if best is None or specks < best[0]:
                best = (specks, trial)
            if specks <= SPECKLED:
                break
        for attempt in range(1, TRIES):
            trial = path.with_name(f".{path.stem}-try{attempt}.png")
            if trial == best[1]:
                trial.replace(path)
            else:
                trial.unlink(missing_ok=True)
        return path

    def _make(self, asked, seed, path, doing, on_step, cancelled):
        path.parent.mkdir(parents=True, exist_ok=True)
        job = self._call("/sdcpp/v1/img_gen", {
            **asked, "width": SIZE, "height": SIZE, "seed": int(seed), "batch_count": 1,
            "sample_params": {"sample_steps": STEPS},
        })
        job_id = job["id"]
        told = None
        while True:
            if self.process.poll() is not None:
                raise RuntimeError(f"The picture program stopped. {self._last_words()}")
            if cancelled and cancelled():
                with_no_fuss(lambda: self._call(f"/sdcpp/v1/jobs/{job_id}/cancel", {}))
                raise Cancelled()
            state = self._call(f"/sdcpp/v1/jobs/{job_id}")
            status = state.get("status")
            progress = state.get("progress") or {}
            if on_step and status in ("queued", "generating"):
                stage = progress.get("stage")
                if stage == "sampling" and progress.get("total"):
                    step = (doing, progress.get("completed") or 0, progress["total"])
                else:
                    step = (STAGES.get(stage, "Loading the picture model"), 0, 0)
                if step != told:
                    told = step
                    on_step(*step)
            if status == "completed":
                break
            if status == "cancelled":
                raise Cancelled()
            if status == "failed":
                raise RuntimeError(f"The picture could not be made: {json.dumps(state.get('error'))[:300]}")
            time.sleep(0.4)
        image = _first_image(state.get("result"))
        if not image:
            raise RuntimeError("The picture program answered without a picture.")
        path.write_bytes(base64.b64decode(image.split(",", 1)[-1]))
        return path

    def stop(self):
        """End the picture program and wait until it is gone, so its memory is free for what comes next."""
        if not self.process:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process = None
        self.kind = None


def _encode_ref(path, max_size=SIZE):
    """Base64-encoded PNG for a reference image, capped at `max_size` so large photos or webp/tif files
    travel cleanly into sd-server without blowing up memory."""
    path = Path(path)
    try:
        from PIL import Image

        im = Image.open(path).convert("RGB")
        if max(im.size) > max_size:
            scale = max_size / max(im.size)
            im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))),
                           Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return base64.b64encode(path.read_bytes()).decode()


def _die_with_parent():
    """Run in the picture program as it starts: if whatever started it dies, it goes too (Linux), so the
    graphics card is never left full with nobody using it."""
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)   # PR_SET_PDEATHSIG
    except OSError:
        pass


def speckle(before, after):
    """How much rougher the plain parts of a picture have become: about 1 for a clean change, 4 and up when
    the background has filled with specks. 0 if it cannot be measured here."""
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        return 0.0

    def rough(path):                                              # the roughness of each 8 x 8 block
        a = np.asarray(Image.open(path).convert("RGB").resize((512, 512)), float)
        d = np.abs(a[1:, 1:] - a[:-1, :-1]).mean(2)
        return d[:504, :504].reshape(63, 8, 63, 8).mean((1, 3))

    was, now = rough(before), rough(after)
    plain = was < np.percentile(was, 40)
    now_plain = float(np.median(now[plain]))
    return now_plain / max(float(np.median(was[plain])), 0.05) if now_plain > 0.9 else 1.0


def framed(path):
    """Whether a picture has a border drawn round it: a straight line across most of its width near the top
    or bottom, AND one down most of its height near a side, each unlike the background. (A thing's own long
    straight parts, a rotor blade or a mast, give one such line at most, not two at right angles.)"""
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        return False
    a = np.asarray(Image.open(path).convert("L").resize((256, 256)), float)
    unlike = np.abs(a - np.median(a)) > 45
    margin = 56                                                   # the outer fifth of the picture
    rows, cols = unlike.mean(1), unlike.mean(0)
    across = max(rows[:margin].max(), rows[-margin:].max()) > 0.6
    down = max(cols[:margin].max(), cols[-margin:].max()) > 0.6
    return bool(across and down)


def with_no_fuss(action):
    try:
        action()
    except Exception:
        pass


def _first_image(result):
    """The first base64 picture anywhere in a job's result (its shape differs between server versions)."""
    if isinstance(result, dict):
        for key in ("b64_json", "image", "data"):
            if isinstance(result.get(key), str) and len(result[key]) > 1000:
                return result[key]
        for value in result.values():
            found = _first_image(value)
            if found:
                return found
    elif isinstance(result, list):
        for value in result:
            found = _first_image(value)
            if found:
                return found
    return None


def serve():
    proto = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    lock = threading.Lock()

    def emit(event, **fields):
        with lock:
            proto.write(json.dumps({"event": event, **fields}) + "\n")

    painter = Painter()
    jobs = queue.Queue()
    cancelled = set()

    def read_commands():
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("cmd") == "cancel":
                cancelled.add(str(msg.get("id")))
            else:
                jobs.put(msg)
        painter.stop()                                            # the app quit or died: hold nothing for nobody
        proto.flush()
        os._exit(0)

    def leave(*_):
        painter.stop()
        os._exit(0)

    signal.signal(signal.SIGTERM, leave)
    threading.Thread(target=read_commands, daemon=True).start()
    emit("loading")
    gaps = missing("draw")                                        # (the models themselves load with the first job)
    if gaps:
        emit("fatal", message=f"Pictures from a description need {' and '.join(gaps)}. "
                              "Run omamesh-setup --pictures in a terminal.")
        return 1
    emit("ready")
    try:
        while True:
            msg = jobs.get()
            if msg.get("cmd") == "quit":
                return 0
            if msg.get("cmd") not in ("picture", "change"):
                continue
            job_id = str(msg.get("id"))

            def on_step(stage, step, total):
                emit("progress", id=job_id, stage=stage, step=step, total=total)

            def stopped():
                return job_id in cancelled

            try:
                on_step("Loading the picture model", 0, 0)
                if msg["cmd"] == "change":
                    started = time.time()
                    path = painter.change(msg["image"], msg.get("instructions") or [], int(msg.get("seed", 1)),
                                          msg["out"], on_step, stopped)
                    emit("picture", id=job_id, image=str(path), seconds=round(time.time() - started, 1),
                         index=0, count=1)
                    continue
                count = max(1, min(int(msg.get("count", 1)), 8))
                refs = msg.get("refs") or []
                for index in range(count):
                    started = time.time()
                    path = painter.picture(msg["prompt"], int(msg.get("seed", 1)) + index, msg["out"], on_step,
                                           stopped, refs=refs)
                    emit("picture", id=job_id, image=str(path), seconds=round(time.time() - started, 1),
                         index=index, count=count)
            except Cancelled:
                emit("cancelled", id=job_id)
            except Exception as e:
                traceback.print_exc()
                emit("error", id=job_id, message=str(e))
            finally:
                cancelled.discard(job_id)
    finally:
        painter.stop()
