"""Runs on YOUR computer: asks the remote agent for folders and receives transfers. No window code."""
import base64
import gzip
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import relay
from relay import Cancelled, Layout, NotFound, RelayError, brief, long_path

HOME = Path(os.environ.get("GHSYNC_HOME") or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "GitHubSync")
PARTIAL = ".ghsync-part"
SPARE_SPACE = 500_000_000  # bytes to leave free on the destination drive
BAD_NAME = re.compile(r'[<>:"\\|?*\x00-\x1f]')


class Remote:
    """Questions to the agent, answered through Google Drive."""

    def __init__(self, rc):
        self.rc = rc

    def send(self, op, **fields):
        self.rc.put_json(f"req/{relay.new_request_id()}.json", {"op": op, **fields})

    def ask(self, op, timeout=45, **fields):
        rid = relay.new_request_id()
        self.rc.put_json(f"req/{rid}.json", {"op": op, **fields})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.5)
            try:
                reply = self.rc.get_json(f"res/{rid}.json")
            except NotFound:
                continue
            self.rc.delete(f"res/{rid}.json")
            if not reply["ok"]:
                raise RelayError(reply["error"])
            return reply
        self.rc.delete(f"req/{rid}.json")
        raise TimeoutError("The remote computer isn't answering. Is the agent running there?")


class Speed:
    """Average over the last seconds, so the number is readable."""

    def __init__(self, span=12):
        self.points, self.span = deque(), span

    def add(self, when, value):
        if self.points and (value < self.points[-1][1] or when < self.points[-1][0]):
            self.points.clear()
        self.points.append((when, value))
        while when - self.points[0][0] > self.span and len(self.points) > 2:
            self.points.popleft()

    def value(self):
        if len(self.points) < 2:
            return 0.0
        (t0, v0), (t1, v1) = self.points[0], self.points[-1]
        return (v1 - v0) / (t1 - t0) if t1 > t0 else 0.0


def check_manifest(manifest):
    """The file list decides where we write, so refuse anything that could leave the destination."""
    for rel in manifest["dirs"] + [f[0] for f in manifest["files"]]:
        if any(p in ("", ".", "..") or BAD_NAME.search(p) for p in rel.split("/")):
            raise RelayError(f"Unsafe path in the file list: {rel!r}")
    if any(f[1] < 0 for f in manifest["files"]) or not 1024 <= manifest["part"] <= 1 << 30:
        raise RelayError("The file list is damaged.")


class Transfer(threading.Thread):
    """Receives one selection. State is on disk after every part, so it can always resume."""

    def __init__(self, rc, paths, dest, job=None, saved=None):
        super().__init__(daemon=True)
        self.rc, self.remote = rc, Remote(rc)
        self.id, self.paths, self.dest = job or relay.new_job_id(), paths, dest
        saved = saved or {}
        self.done = relay.from_ranges(saved.get("done", []))
        self.names = saved.get("names", {})     # remote top folder -> name used here
        self.errors = dict(saved.get("errors", []))  # file index -> reason
        self.total = saved.get("total", 0)
        self.saved_bytes = saved.get("saved_bytes", 0)
        self.run_id = secrets.token_hex(4)
        self.phase, self.message = "waiting", ""
        self.files = self.live = self.up = 0
        self.down_speed, self.up_speed = Speed(), Speed()
        self.manifest = self.layout = self.status = self.status_name = None
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.busy = {}
        self.skipped = []
        self.report_path = None

    # ---- state on disk

    @staticmethod
    def folder():
        return HOME / "jobs"

    def save(self):
        self.folder().mkdir(parents=True, exist_ok=True)
        state = {"paths": self.paths, "dest": self.dest, "names": self.names, "total": self.total,
                 "saved_bytes": self.saved_bytes, "done": relay.to_ranges(self.done),
                 "errors": list(self.errors.items())}
        tmp = self.folder() / f"{self.id}.tmp"
        tmp.write_text(json.dumps(state), "utf-8")
        os.replace(tmp, self.folder() / f"{self.id}.json")

    @classmethod
    def unfinished(cls, rc):
        out = []
        for path in sorted(cls.folder().glob("j*.json"), key=lambda p: p.stat().st_mtime):
            if relay.JOB_RE.match(path.stem):
                saved = json.loads(path.read_text("utf-8"))
                job = cls(rc, saved["paths"], saved["dest"], path.stem, saved)
                job.phase = "stopped"
                out.append(job)
        return out

    def forget(self):
        for suffix in (".json", ".manifest.gz"):
            (self.folder() / (self.id + suffix)).unlink(missing_ok=True)

    def again(self):
        """A fresh thread that continues this transfer."""
        saved = json.loads((self.folder() / f"{self.id}.json").read_text("utf-8"))
        return Transfer(self.rc, self.paths, self.dest, self.id, saved)

    def discard(self):
        """Gives up: removes our half-received files and tells the agent to clean up."""
        try:
            self.load_manifest()
            for index in range(len(self.manifest["files"])):
                Path(self.local(index) + PARTIAL).unlink(missing_ok=True)
        except (OSError, KeyError, RelayError):
            pass  # nothing was written yet
        self.forget()
        self.remote.send("finish", job=self.id)

    # ---- the transfer

    def run(self):
        relay.keep_awake(True)
        try:
            self.save()
            self.phase = "scanning"
            self.pull()
            self.fetch_manifest()
            self.prepare()
            self.phase = "receiving"
            self.receive()
            self.finish()
        except Cancelled:
            self.phase = "stopped"
        except Exception as e:
            self.message = brief(e)
            self.phase = "error"
        finally:
            relay.keep_awake(False)
            if self.phase != "done":
                try:
                    self.remote.send("stop", job=self.id)
                except (RelayError, Cancelled):
                    pass

    def pull(self):
        with self.lock:
            have = relay.to_ranges(self.done)
        self.remote.send("pull", job=self.id, paths=self.paths, have=have, run=self.run_id)

    def read_status(self):
        """True when the agent has reported something new."""
        name = max((n for n in self.rc.list("res") if n.startswith(f"{self.id}.s")), default=None)
        if name in (None, self.status_name):
            return False
        try:
            status = self.rc.get_json(f"res/{name}")
        except NotFound:
            return False  # just replaced by a newer one
        self.status_name = name
        if status["run"] != self.run_id:
            return False
        if status["phase"] == "error":
            raise RuntimeError(f"Remote computer: {status['error']}")
        self.status = status
        self.up = status["up"]
        self.up_speed.add(status["t"], status["up"])
        return True

    def load_manifest(self):
        if self.manifest is None:
            data = (self.folder() / f"{self.id}.manifest.gz").read_bytes()
            self.manifest = json.loads(gzip.decompress(data).decode("utf-8", "surrogatepass"))
            check_manifest(self.manifest)

    def fetch_manifest(self):
        heard, failures = time.monotonic(), 0
        while True:
            if self.cancel.wait(1):
                raise Cancelled
            try:
                if self.read_status():
                    heard, self.message, failures = time.monotonic(), "", 0
                    self.files, self.total = self.status["files"], self.status["bytes"] or self.total
                    if self.status["phase"] != "scan":
                        break
                elif time.monotonic() - heard > 45:
                    self.message = "Waiting for the remote computer"
                    self.pull()
                    heard = time.monotonic()
            except RelayError as e:
                failures += 1
                self.message = f"Retrying: {brief(e)}"
                self.cancel.wait(min(30, 2 ** min(failures, 5)))
        path = self.folder() / f"{self.id}.manifest.gz"
        if not path.exists():
            data = self.rc.get_bytes(f"res/{self.id}.manifest.gz")
            tmp = path.with_suffix(".new")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        self.load_manifest()
        if self.manifest["sig"] != self.status["sig"]:
            raise RuntimeError("The remote computer lost its file list. Remove this transfer and start it again.")

    def prepare(self):
        files = self.manifest["files"]
        self.layout = Layout([f[1] for f in files], self.manifest["part"])
        self.files, self.total = len(files), self.layout.total
        self.saved_bytes = sum(self.layout.length(k) for k in self.done)
        self.skipped = self.manifest["skipped"]
        free = shutil.disk_usage(self.dest).free
        needed = self.total - self.saved_bytes + SPARE_SPACE
        if free < needed:
            raise RuntimeError(f"Not enough space in {self.dest}: {needed / 1e9:.1f} GB needed, "
                               f"{free / 1e9:.1f} GB free")
        if not self.names:  # never write into something that already exists
            for top in dict.fromkeys(r.split("/")[0] for r in self.manifest["dirs"] + [f[0] for f in files]):
                stem, ext = (top, "") if top in self.manifest["dirs"] else os.path.splitext(top)
                name, n = top, 2
                while os.path.lexists(os.path.join(self.dest, name)):
                    name, n = f"{stem} ({n}){ext}", n + 1
                self.names[top] = name
            self.save()
        for rel in self.manifest["dirs"]:
            os.makedirs(self.target(rel), exist_ok=True)
        self.left = [0] * len(files)  # parts still missing per file
        for k in range(self.layout.count):
            for index, _, _ in self.layout.pieces(k):
                self.left[index] += k not in self.done
        for k in self.done:           # stopped between saving a part and naming its files
            for index, _, _ in self.layout.pieces(k):
                if self.left[index] == 0:
                    self.complete(index)

    def target(self, rel):
        top, _, rest = rel.partition("/")
        return long_path(os.path.join(self.dest, self.names[top], *(rest.split("/") if rest else [])))

    def local(self, index):
        return self.target(self.manifest["files"][index][0])

    def receive(self):
        folder, count = f"data/{self.id}", self.layout.count
        heard = moved = time.monotonic()
        last_list = last_status = failures = 0
        ready = []  # parts waiting on Drive
        with ThreadPoolExecutor(relay.WORKERS) as pool:
            try:
                while len(self.done) < count or self.busy:
                    now = time.monotonic()
                    for k in [k for k, f in self.busy.items() if f.done()]:
                        error = self.busy.pop(k).exception()
                        if error is None:
                            failures, self.message, moved, heard = 0, "", now, now
                        elif isinstance(error, RelayError):
                            failures += 1
                            self.message = f"Retrying: {brief(error)}"
                            self.cancel.wait(min(30, 2 ** min(failures, 5)))
                        else:
                            raise error
                    if self.cancel.is_set():
                        raise Cancelled
                    try:
                        if now - last_list > 1:
                            last_list = now
                            found = map(relay.PART_RE.match, sorted(self.rc.list(folder)))
                            ready = [k for k in (int(m[1]) for m in found if m) if k < count]
                        while ready and len(self.busy) < relay.WORKERS:
                            k = ready.pop(0)
                            if k not in self.busy:
                                self.busy[k] = pool.submit(self.fetch, folder, k)
                                moved = now
                        if now - last_status > 3:
                            last_status = now
                            if self.read_status():
                                heard, self.message = now, ""
                        self.measure()
                    except RelayError as e:
                        failures += 1
                        self.message = f"Retrying: {brief(e)}"
                        self.cancel.wait(min(30, 2 ** min(failures, 5)))
                    lost = self.status["phase"] == "sent" and not self.busy and now - moved > 25
                    if len(self.done) < count and (lost or now - heard > 45):
                        if not lost:
                            self.message = "Waiting for the remote computer"
                        try:
                            self.pull()
                        except RelayError:
                            pass
                        heard = moved = now
                    self.cancel.wait(0.3)
            except BaseException:
                self.cancel.set()
                raise

    def measure(self):
        moving = self.rc.moving(self.id) if self.busy else {}
        with self.lock:
            live = sum(min(size, self.layout.length(int(m[1]))) for name, size in moving.items()
                       if (m := relay.PART_RE.match(name)) and int(m[1]) not in self.done)
            self.live = max(self.live, min(self.total, self.saved_bytes + live))
        self.down_speed.add(time.monotonic(), self.live)

    def fetch(self, folder, k):
        name = relay.part_name(k)
        if k not in self.done:
            tmp = self.rc.tmp / f"{self.id}-{secrets.token_hex(4)}"
            tmp.mkdir()
            try:
                self.rc.copy(self.rc.fs, f"{folder}/{name}", tmp, name, self.id, self.cancel)
                errors = relay.check_part(tmp / name, k, self.layout.length(k))
                self.write(tmp / name, k)
            except NotFound:
                return  # listed, but gone again; the agent will send it once more if needed
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            with self.lock:
                self.done.add(k)
                self.saved_bytes += self.layout.length(k)
                self.errors.update(errors)
                self.save()
                ready = []
                for index, _, _ in self.layout.pieces(k):
                    self.left[index] -= 1
                    if self.left[index] == 0:
                        ready.append(index)
            for index in ready:
                self.complete(index)
        self.rc.delete(f"{folder}/{name}")

    def write(self, part, k):
        with open(part, "rb") as source:
            for index, offset, length in self.layout.pieces(k):
                path = self.local(index) + PARTIAL
                with open(os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)), "r+b") as out:
                    out.seek(offset)
                    while length:
                        block = source.read(min(4 << 20, length))
                        out.write(block)
                        length -= len(block)

    def complete(self, index):
        """Every byte is here: give the file its real name and date, or drop it if it was unreadable."""
        path = self.local(index)
        if not os.path.exists(path + PARTIAL):
            return
        if index in self.errors:
            os.remove(path + PARTIAL)
            return
        _, size, mtime = self.manifest["files"][index]
        if os.path.getsize(path + PARTIAL) != size:
            raise RuntimeError(f"{path} has the wrong size after the transfer")
        for attempt in range(20):  # a virus scanner may hold the file for a moment
            try:
                os.utime(path + PARTIAL, ns=(mtime, mtime))
                os.rename(path + PARTIAL, path)
                return
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.5)

    def finish(self):
        for index, (_, size, mtime) in enumerate(self.manifest["files"]):
            if size == 0 and not os.path.exists(self.local(index)):
                open(self.local(index), "xb").close()
                os.utime(self.local(index), ns=(mtime, mtime))
        missed = self.skipped + [[self.manifest["files"][i][0], why] for i, why in sorted(self.errors.items())]
        if missed:
            first = next(iter(self.names.values()))
            path, n = Path(self.dest) / f"{first} - not copied.txt", 2
            while path.exists():
                path, n = path.with_name(f"{first} - not copied ({n}).txt"), n + 1
            path.write_text("".join(f"{rel}\t{why}\n" for rel, why in missed), "utf-8", "replace")
            self.report_path = str(path)
        self.skipped = missed
        self.live = self.up = self.total
        self.phase, self.message = "done", ""
        self.forget()
        try:
            self.remote.send("finish", job=self.id)
        except RelayError:
            pass  # the agent also cleans up by itself after a while

    def eta(self):
        speed = self.down_speed.value()
        return (self.total - self.live) / speed if speed > 1000 else None


# ---------------------------------------------------------------- pairing

def own_client(remote_name):
    done = subprocess.run([relay.find_rclone(), "config", "dump"], capture_output=True, timeout=30,
                          creationflags=relay.CREATE_NO_WINDOW)
    conf = json.loads(done.stdout or b"{}").get(remote_name) or {}
    if conf.get("type") != "drive":
        raise RelayError(f"rclone has no Google Drive called '{remote_name}' on this computer.")
    if not conf.get("client_id") or not conf.get("client_secret"):
        raise RelayError(f"'{remote_name}' uses rclone's shared Google client, which is being retired. "
                         "Give it your own client id first: https://rclone.org/drive/#making-your-own-client-id")
    return conf["client_id"], conf["client_secret"]


def make_pairing_code(remote_name, folder, cancel):
    """Opens Google's sign-in for a second, limited login (drive.file) and packs it for the remote PC."""
    client_id, client_secret = own_client(remote_name)
    with tempfile.TemporaryDirectory() as tmp:
        conf = Path(tmp) / "pair.conf"
        conf.write_text(f"[ghsync]\ntype = drive\nclient_id = {client_id}\n"
                        f"client_secret = {client_secret}\nscope = drive.file\n")
        proc = subprocess.Popen([relay.find_rclone(), "config", "reconnect", "ghsync:", "--auto-confirm",
                                 "--config", str(conf)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=relay.CREATE_NO_WINDOW)
        deadline = time.monotonic() + 300
        while proc.poll() is None:
            if cancel.wait(0.3) or time.monotonic() > deadline:
                proc.kill()
                proc.wait()
                raise RelayError("Google sign-in was not finished.")
        match = re.search(r"^token = (.+)$", conf.read_text("utf-8"), re.M)
        token = json.loads(match[1]).get("refresh_token") if match else None
    if not token:
        raise RelayError("Google sign-in did not succeed.")
    return relay.pack_pairing(client_id, client_secret, token, folder)
