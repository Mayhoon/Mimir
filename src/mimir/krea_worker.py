"""The Krea worker: draws the queue on the PC with the graphics card.

    mimir krea-worker            run it (Ctrl+C ends it)

It asks Mímir for work every few seconds and draws one prompt at a time with
stable-diffusion.cpp. While the queue is stopped it only asks. Before each
prompt it looks whether the card is free: no other Krea run, enough video
memory, no load. Otherwise it waits and says why on the Krea page.

Settings, from the environment or from <krea>/queue/worker.json
({"url": "...", "token": "mm_..."}):
    MIMIR_URL, MIMIR_TOKEN   where Mímir is, and a write token
    KREA                     the generator's folder (default ~/LocalAI/krea2)

Pictures go to <krea>/queue/<project>/<batch>/<name>_<id>_<nn>.png and
nowhere else: a prompt cannot name a place to write to. Windows only, like
the generator's build.

A browser cannot open a folder. So the worker tells Windows that it opens
mimir-krea: links, and "Open folder" on the Krea page is such a link:
mimir-krea:<project>/<batch>. It can only open folders of the queue.
"""

from __future__ import annotations

import ctypes
import json
import logging
import logging.handlers
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import unquote

import certifi
import httpx

from .krea_names import file_name, folder_name, safe

log = logging.getLogger("krea")

IDLE_WAIT, BUSY_WAIT, BEAT_EVERY = 15, 10, 4
# Krea takes about 7.4 GB for its model and some for the rest.
MIN_FREE_MB = 8500
BUSY_PERCENT = 50
# Larger pictures than this do not fit when they are decoded in one piece.
TILE_FROM = 2_000_000
# Someone drawing a series by hand has short gaps between pictures. Stepping
# into one would make their next run fail, so Krea must have been quiet a while.
QUIET_SECONDS = 120
_others_seen: float | None = None
_looked: float | None = None


def _others_draw() -> bool:
    tasks = _output("tasklist", "/fo", "csv", "/nh").lower()
    return '"sd-cli.exe"' in tasks or '"sd-server.exe"' in tasks
NO_WINDOW = 0x08000000 | 0x00004000     # CREATE_NO_WINDOW, BELOW_NORMAL_PRIORITY_CLASS
PICTURES = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
LINK = "mimir-krea"

# What the generator writes into its log, in this order for every picture.
# Its loading bars look like the step bars but count MB/s.
_BEGUN = re.compile(r"generating image: (\d+)/\d+ - seed (\d+)")
_STEP = re.compile(r"\|\s*(\d+)/(\d+) -\s+[\d.]+(?:s/it|it/s)")
_SAMPLED = re.compile(r"sampling completed, taking ([\d.]+)s")
_DECODING = re.compile(r"decoding \d+ latents")
_REMARK = re.compile(r"^\[[WE]\] (.+?)(?: --- \S+:\d+)?$")
# Said on every run, about a part of the text model that is not used.
_USUAL = "no vision weights detected"


def read_progress(text: str) -> dict:
    """How far a run is, from the generator's log so far. The pictures of one
    prompt are drawn one after the other, then turned into files together."""
    p: dict = {"phase": "loading", "pictures": [], "remarks": []}
    for line in re.split(r"[\r\n]+", text):
        if m := _BEGUN.search(line):
            p["phase"] = "drawing"
            p["pictures"].append({"seed": int(m[2]), "step": 0, "steps": None, "seconds": None})
        elif m := _REMARK.match(line):
            if _USUAL not in line and m[1] not in p["remarks"]:
                p["remarks"].append(m[1])
        elif p["phase"] == "drawing" and (m := _STEP.search(line)):
            p["pictures"][-1].update(step=int(m[1]), steps=int(m[2]))
        elif p["phase"] == "drawing" and (m := _SAMPLED.search(line)):
            p["pictures"][-1]["seconds"] = float(m[1])
        elif _DECODING.search(line):
            p["phase"] = "saving"
    return p


def linked_folder(link: str, out: Path) -> Path:
    """The folder a mimir-krea: link means, or the nearest one above it that
    exists. Any web page can use such a link, so it never leaves the queue."""
    folder = out
    for part in unquote(link.partition(":")[2]).strip("/").split("/", 1):
        if not part or not (folder / safe(part)).is_dir():
            break
        folder /= safe(part)
    return folder


def register_link() -> None:
    """Have Windows hand mimir-krea: links to this program, for this user only."""
    import winreg
    python = Path(sys.executable).with_name("pythonw.exe")      # no console window
    key = rf"Software\Classes\{LINK}"
    for sub, name, value in (("", "", "Mimir Krea folder"), ("", "URL Protocol", ""),
                             (r"\shell\open\command", "", f'"{python}" -m mimir.krea_worker "%1"')):
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key + sub) as k:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def _output(*cmd: str) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=20, check=True,
                          creationflags=NO_WINDOW).stdout


def _gpu() -> tuple[int, int]:
    line = _output("nvidia-smi", "--query-gpu=memory.free,utilization.gpu", "--format=csv,noheader,nounits")
    free, load = line.splitlines()[0].split(",")
    return int(free), int(load)


def in_the_way() -> str:
    """Why the card cannot be used now, or an empty string."""
    global _others_seen, _looked
    try:
        fresh = _looked is None or time.monotonic() - _looked > QUIET_SECONDS
        others = _others_draw()
        # The first look in a while may fall into a gap: look on for some seconds.
        for _ in range(4 if fresh else 0):
            if others:
                break
            time.sleep(3)
            others = _others_draw()
        _looked = time.monotonic()
        if others:
            _others_seen = time.monotonic()
            return "waiting, Krea is in use by someone else"
        if _others_seen is not None and time.monotonic() - _others_seen < QUIET_SECONDS:
            return "waiting, Krea was in use by someone else a moment ago"
        free, load = _gpu()
        if free < MIN_FREE_MB:
            return f"waiting, the graphics card is in use ({free / 1024:.1f} GB free, {MIN_FREE_MB / 1024:.1f} needed)"
        if load > BUSY_PERCENT:
            time.sleep(3)
            if min(load, _gpu()[1]) > BUSY_PERCENT:
                return f"waiting, the graphics card is busy ({load} %)"
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as e:
        return f"waiting, cannot tell whether the graphics card is free: {e}"
    return ""


def keep_awake(on: bool) -> None:
    """The PC must not fall asleep over a long queue; the screen may."""
    if os.name == "nt":
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (1 if on else 0))


class Worker:
    def __init__(self, url: str, token: str, krea: Path, *, client: httpx.Client | None = None):
        self.krea, self.out = krea, krea / "queue"
        self.host = socket.gethostname()
        # certifi: Python on this PC rejects the certificate with Windows' own store.
        self.http = client or httpx.Client(
            base_url=url, timeout=20, headers={"Authorization": f"Bearer {token}"},
            verify=ssl.create_default_context(cafile=certifi.where()))

    def call(self, what: str, **data) -> dict:
        r = self.http.post(f"/api/krea/{what}", json=data)
        if r.is_error:
            raise httpx.HTTPError(f"{what}: {r.status_code} {r.text[:200]}")
        return r.json()

    def command(self, job: dict, target: Path) -> list[str]:
        m = self.krea / "models"
        prompt = job["prompt"] + ("<lora:krea-2-pixelart-16x16:1>" if job["pixel_lora"] else "")
        cmd = [str(self.krea / "runner/sd-cli.exe"), "--diffusion-model", str(m / "krea2_turbo-iq4_xs.gguf"),
               "--llm", str(m / "Qwen3-VL-4B-Instruct-Q4_K_M.gguf"), "--vae", str(m / "wan_2.1_vae.safetensors"),
               "--params-backend", "te=disk,vae=disk", "--max-vram", "7.4", "-p", prompt,
               "-W", str(job["width"]), "-H", str(job["height"]), "--steps", "8", "--cfg-scale", "1.0",
               "--sampling-method", "euler", "-s", str(job["seed"]), "-b", str(job["count"]),
               "-o", str(target / "%02d.png")]
        if job["pixel_lora"]:
            cmd += ["--lora-model-dir", str(m)]
        if job["init_image"]:
            cmd += ["-i", job["init_image"], "--strength", str(job["strength"])]
        if job.get("mask_image"):
            cmd += ["--mask", job["mask_image"]]
        if job["width"] * job["height"] > TILE_FROM:
            cmd += ["--vae-tiling"]
        return cmd

    def draw(self, job: dict) -> dict | None:
        """Draw one job. Returns what to report, or None if it was taken away."""
        for given in filter(None, (job["init_image"], job.get("mask_image"))):
            if Path(given).suffix.lower() not in PICTURES or not Path(given).is_file():
                return {"status": "failed", "error": f"no such picture on {self.host}: {given}"}
        folder = self.out / folder_name(job["project"], job["batch"])
        logs = self.out / "logs"
        # Drawn beside its place and moved when whole: a stopped run leaves nothing behind.
        part = self.out / "part" / job["short_id"]
        shutil.rmtree(part, ignore_errors=True)
        for d in (part, logs):
            d.mkdir(parents=True, exist_ok=True)
        log_file = logs / f"{job['short_id']}.log"
        began, beaten = time.monotonic(), time.monotonic()
        limit = 600 + 120 * job["count"]

        def progress() -> dict | None:
            try:
                return read_progress(log_file.read_text("utf-8", "replace"))
            except (OSError, ValueError, IndexError):       # only for the page: never a reason to fail
                return None
        try:
            with log_file.open("w", encoding="utf-8") as f:
                proc = subprocess.Popen(self.command(job, part), stdout=f, stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
                try:
                    while proc.poll() is None:
                        time.sleep(0.5)
                        if time.monotonic() - began > limit:
                            return {"status": "failed", "progress": progress(),
                                    "error": f"took longer than {limit // 60} minutes, see {log_file}"}
                        if time.monotonic() - beaten >= BEAT_EVERY:
                            beaten = time.monotonic()
                            try:
                                if not self.call("beat", id=job["id"], attempt=job["attempts"], progress=progress())["continue"]:
                                    return None
                            except (httpx.HTTPError, ValueError) as e:
                                log.warning("Mímir does not answer, drawing on: %s", e)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
            drawn = sorted(part.glob("*.png"))
            if proc.returncode or len(drawn) < job["count"]:
                tail = " ".join(log_file.read_text("utf-8", "replace").split()[-40:])
                return {"status": "failed", "progress": progress(),
                        "error": f"Krea failed (code {proc.returncode}), see {log_file}: {tail}"}
            folder.mkdir(parents=True, exist_ok=True)
            files = []
            for i, p in enumerate(drawn, 1):
                to = folder / file_name(job["name"], job["short_id"], i)
                os.replace(p, to)
                files.append(to.as_posix())
            return {"status": "done", "files": files, "seconds": round(time.monotonic() - began, 1),
                    "progress": progress()}
        except OSError as e:
            return {"status": "failed", "error": f"{type(e).__name__}: {e}"}
        finally:
            shutil.rmtree(part, ignore_errors=True)

    def report(self, job: dict, result: dict) -> None:
        for wait in (2, 5, 10, 20, 30, 60, 0):
            try:
                self.call("finish", id=job["id"], attempt=job["attempts"], **result)
                return
            except (httpx.HTTPError, ValueError) as e:
                log.warning("could not report %s: %s", job["short_id"], e)
                time.sleep(wait)

    def step(self) -> int:
        """One round: ask, and draw if there is something to. Returns the seconds to wait."""
        about = {"host": self.host, "out": self.out.as_posix()}
        if not self.call("next", **about, claim=False, note=self.note)["running"]:
            self.note = ""
            keep_awake(False)
            return IDLE_WAIT
        self.note = in_the_way()
        got = self.call("next", **about, claim=not self.note, note=self.note)
        job = got["job"]
        if job is None:
            return BUSY_WAIT if got["running"] else IDLE_WAIT
        keep_awake(True)
        log.info("drawing %s %s/%s %s", job["short_id"], job["project"], job["batch"], job["name"])
        try:
            result = self.draw(job)
        except KeyboardInterrupt:
            self.report(job, {"status": "queued"})
            raise
        if result is None:
            log.info("%s was stopped", job["short_id"])
            return 1
        log.info("%s: %s %s", job["short_id"], result["status"], result.get("error") or "")
        self.report(job, result)
        return 1

    note = ""

    def run(self) -> None:
        while True:
            try:
                wait = self.step()
            except (httpx.HTTPError, ValueError) as e:
                log.warning("Mímir does not answer: %s", e)
                keep_awake(False)
                wait = 30
            time.sleep(wait)


def only_one(folder: Path):
    """An open, locked file: a second worker would fight for the card."""
    import msvcrt
    f = (folder / "worker.lock").open("a+")
    try:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        raise SystemExit("a Krea worker is already running")
    return f


def main() -> None:
    if os.name != "nt":
        raise SystemExit("the Krea worker runs on Windows, where the generator is")
    krea = Path(os.environ.get("KREA") or Path.home() / "LocalAI/krea2")
    if not (krea / "runner/sd-cli.exe").is_file():
        raise SystemExit(f"no Krea in {krea}; set KREA to its folder")
    out = krea / "queue"
    out.mkdir(exist_ok=True)
    if len(sys.argv) > 1 and sys.argv[1].lower().startswith(LINK + ":"):
        os.startfile(linked_folder(sys.argv[1], out))
        return
    file = out / "worker.json"
    saved = json.loads(file.read_text("utf-8")) if file.is_file() else {}
    url = os.environ.get("MIMIR_URL") or saved.get("url")
    token = os.environ.get("MIMIR_TOKEN") or saved.get("token")
    if not url or not token:
        raise SystemExit(f"set MIMIR_URL and MIMIR_TOKEN, or put url and token into {file}")
    handlers: list[logging.Handler] = [logging.handlers.RotatingFileHandler(
        out / "worker.log", maxBytes=500_000, backupCount=1, encoding="utf-8")]
    if sys.stderr is not None:              # pythonw has none
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=handlers)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    lock = only_one(out)
    try:
        register_link()
    except OSError as e:
        log.warning("Open folder will not work on the Krea page: %s", e)
    log.info("ready, asking %s", url)
    try:
        Worker(url, token, krea).run()
    except KeyboardInterrupt:
        pass
    finally:
        keep_awake(False)
        lock.close()


if __name__ == "__main__":
    main()
