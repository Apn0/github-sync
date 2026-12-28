"""Runs on the REMOTE computer. No window. Read-only: it never changes the drives it shares.

    python agent.py pair              paste the pairing code (once)
    python agent.py check             test the Google Drive connection
    python agent.py start --roots D   run in the background, sharing D:\\
    python agent.py status
    python agent.py stop
"""
import argparse
import getpass
import gzip
import json
import logging
import logging.handlers
import os
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import relay
from relay import Cancelled, Layout, PartWriter, RelayError, brief, long_path, part_name

DATA = Path(os.environ.get("GHSYNC_AGENT_DATA") or Path(__file__).resolve().parent / "agent_data")
HIDDEN_NAMES = {"$recycle.bin", "system volume information"}
ABANDONED_AFTER = 30 * 60  # seconds without the other side taking a part
AHEAD_ENTRIES, AHEAD_SECONDS = 3000, 1.5  # how far a listing looks into subfolders
LINK_TAGS = {0xA000000C, 0xA0000003}  # symbolic link, junction / mount point

log = logging.getLogger("agent")


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in LINK_TAGS


class Shares:
    """The only folders this agent will read."""

    def __init__(self, roots):
        self.roots = []
        for root in roots:
            root = root.strip().strip('"')
            if len(root.rstrip(":\\/")) == 1:
                root = root[0].upper() + ":\\"
            self.roots.append(os.path.abspath(root))

    def check(self, path):
        real = os.path.normcase(os.path.realpath(path))
        for root in self.roots:
            base = os.path.normcase(os.path.realpath(root))
            if real == base or real.startswith(base.rstrip("\\/") + os.sep):
                return os.path.abspath(path)
        raise PermissionError(f"{path} is not shared by the remote computer")

    def describe(self):
        out = []
        for root in self.roots:
            try:
                usage = shutil.disk_usage(root)
                out.append({"path": root, "total": usage.total, "free": usage.free})
            except OSError as e:
                out.append({"path": root, "error": e.strerror or str(e)})
        return out

    def list(self, path):
        path = self.check(path)
        entries = []
        with os.scandir(long_path(path)) as it:
            for item in it:
                if item.name.lower() in HIDDEN_NAMES:
                    continue
                try:
                    info = item.stat(follow_symlinks=False)
                    if is_link(info):
                        continue
                    entries.append([item.name, stat.S_ISDIR(info.st_mode), info.st_size,
                                    int(info.st_mtime)])
                except OSError:
                    continue
        return entries

    def list_ahead(self, paths):
        """{folder: entries} for these folders and as many subfolders as fit the budget.

        A Drive round trip takes seconds, so sending more at once makes browsing feel instant.
        """
        folders, queue, count = {}, list(paths), 0
        stop = time.monotonic() + AHEAD_SECONDS
        while queue and (len(folders) < len(paths) or (count < AHEAD_ENTRIES and time.monotonic() < stop)):
            path = queue.pop(0)
            try:
                entries = self.list(path)
            except OSError as e:
                folders[path] = brief(e)
                continue
            folders[path] = entries
            count += len(entries)
            queue += [os.path.join(path, e[0]) for e in sorted(entries, key=lambda e: e[0].lower()) if e[1]]
        return folders


class Job(threading.Thread):
    """One transfer: lists the files, then keeps up to WINDOW parts ready on Drive."""

    def __init__(self, rc, shares, message, part_size):
        super().__init__(daemon=True)
        self.rc, self.shares, self.part_size = rc, shares, part_size
        self.id, self.paths = message["job"], message["paths"]
        self.cancel = threading.Event()
        self.forget = False
        self.lock = threading.Lock()
        self.sent = {}       # part -> time it reached Drive
        self.flying = set()  # parts being uploaded now
        self.store = DATA / "jobs" / f"{self.id}.json.gz"
        self.phase, self.error, self.status_name = "scan", "", None
        self.files, self.bytes, self.layout, self.sig = 0, 0, None, ""
        self.update(message)

    def update(self, message):
        """The other side (re)asks: trust its list of parts it already has."""
        with self.lock:
            self.run_id = message["run"]
            self.have = relay.from_ranges(message["have"])
            self.sent.clear()
            self.recheck = True

    def run(self):
        relay.keep_awake(True)
        finished = threading.Event()

        def keep_reporting():
            while not finished.is_set():
                self.report()
                finished.wait(2.5)

        reporter = threading.Thread(target=keep_reporting, daemon=True)
        reporter.start()
        try:
            self.work()
        except Cancelled:
            pass
        except Exception as e:
            log.exception("job %s failed", self.id)
            self.phase, self.error = "error", brief(e)
        finally:
            finished.set()
            reporter.join()
            relay.keep_awake(False)
        if self.phase == "error":
            self.report()
        else:
            cleanup(self.rc, self.id, self.forget)

    def work(self):
        saved = self.load()
        if saved is None:
            saved = self.scan()
            self.store.parent.mkdir(parents=True, exist_ok=True)
            self.store.write_bytes(gzip.compress(json.dumps(saved).encode("utf-8", "surrogatepass")))
        manifest, tops = saved["manifest"], saved["tops"]
        for path in tops.values():
            self.shares.check(path)
        self.list, self.sig = manifest["files"], manifest["sig"]
        self.layout = Layout([f[1] for f in self.list], manifest["part"])
        self.files, self.bytes = len(self.list), self.layout.total
        self.tops = tops
        self.retry(lambda: self.rc.put_json(f"res/{self.id}.manifest.gz", manifest, packed=True))
        self.phase = "send"
        self.send()

    def load(self):
        try:
            return json.loads(gzip.decompress(self.store.read_bytes()).decode("utf-8", "surrogatepass"))
        except (OSError, EOFError, ValueError):
            return None

    def scan(self):
        files, dirs, skipped, tops = [], [], [], {}
        for path in self.paths:
            path = self.shares.check(path)
            top = os.path.basename(path.rstrip("\\/")) or path[0] + " drive"
            tops[top] = path
            if os.path.isfile(long_path(path)):
                info = os.stat(long_path(path))
                files.append([top, info.st_size, info.st_mtime_ns])
                continue
            stack = [top]
            while stack:
                if self.cancel.is_set():
                    raise Cancelled
                rel = stack.pop()
                dirs.append(rel)
                try:
                    with os.scandir(self.locate(tops, rel)) as it:
                        for item in it:
                            child = f"{rel}/{item.name}"
                            if item.name.lower() in HIDDEN_NAMES:
                                continue
                            try:
                                info = item.stat(follow_symlinks=False)
                            except OSError as e:
                                skipped.append([child, brief(e)])
                                continue
                            if is_link(info):
                                skipped.append([child, "link to another place"])
                            elif stat.S_ISDIR(info.st_mode):
                                stack.append(child)
                            else:
                                files.append([child, info.st_size, info.st_mtime_ns])
                                self.bytes += info.st_size
                except OSError as e:
                    skipped.append([rel, brief(e)])
                self.files = len(files)
        files.sort(key=lambda f: f[0].lower())
        # Small transfers get smaller parts, so the first data arrives early.
        part = min(self.part_size, max(self.part_size // 8, sum(f[1] for f in files) // 64))
        return {"tops": tops, "manifest": {"sig": secrets.token_hex(8), "part": part, "dirs": sorted(dirs),
                                           "files": files, "skipped": skipped}}

    @staticmethod
    def locate(tops, rel):
        top, _, rest = rel.partition("/")
        return long_path(os.path.join(tops[top], *rest.split("/")) if rest else tops[top])

    def send(self):
        folder, last_list = f"data/{self.id}", 0
        last_taken, taken, failures = time.monotonic(), set(), 0
        self.retry(lambda: self.rc.mkdir(folder))
        with ThreadPoolExecutor(relay.WORKERS) as pool:
            running = {}
            while not self.cancel.is_set():
                now = time.monotonic()
                for k in [k for k, f in running.items() if f.done()]:
                    error = running.pop(k).exception()
                    with self.lock:
                        self.flying.discard(k)
                        if error is None:
                            self.sent[k] = now
                    if error is None:
                        failures, self.error = 0, ""
                    elif not isinstance(error, Cancelled):
                        failures += 1
                        self.error = brief(error)
                        log.warning("part %s: %s", k, self.error)
                        self.cancel.wait(min(30, 2 ** min(failures, 5)))
                if now - last_list > 2 or self.recheck:
                    try:
                        names = self.rc.list(folder)
                        present = {int(m[1]) for m in map(relay.PART_RE.match, names) if m}
                        with self.lock:
                            if self.recheck:
                                self.recheck = False
                                last_taken = now
                                self.sent.update((k, now) for k in present if k not in self.flying)
                            gone = {k for k, t in self.sent.items() if k not in present and now - t > 2}
                        if len(gone) > len(taken):
                            last_taken = now
                        taken = gone
                    except RelayError as e:
                        self.error = brief(e)
                    last_list = now
                with self.lock:
                    waiting = len(self.flying) + len(self.sent) - len(taken & self.sent.keys())
                    todo = (k for k in range(self.layout.count)
                            if k not in self.have and k not in self.sent and k not in self.flying)
                    batch = []
                    while len(self.flying) < relay.WORKERS and waiting < relay.WINDOW:
                        k = next(todo, None)
                        if k is None:
                            break
                        self.flying.add(k)
                        batch.append(k)
                        waiting += 1
                    all_sent = not self.flying and next(todo, None) is None
                for k in batch:
                    running[k] = pool.submit(self.upload, folder, k)
                self.phase = "sent" if all_sent else "send"
                if now - last_taken > ABANDONED_AFTER:
                    log.info("job %s: nobody is receiving, stopping", self.id)
                    self.cancel.set()
                self.cancel.wait(0.3)
        raise Cancelled

    def upload(self, folder, k):
        name = part_name(k)
        tmp = self.rc.tmp / f"{self.id}-{secrets.token_hex(4)}"
        tmp.mkdir()
        try:
            errors, writer = [], PartWriter(tmp / name)
            for index, offset, length in self.layout.pieces(k):
                if self.cancel.is_set():
                    writer.file.close()
                    raise Cancelled
                problem = self.read(index, offset, length, writer)
                if problem:
                    errors.append([index, problem])
            writer.close(k, errors)
            self.rc.copy(tmp, name, self.rc.fs, f"{folder}/{name}", self.id, self.cancel)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def read(self, index, offset, length, writer):
        """Copies one piece; an unreadable piece becomes zeros and is reported, never hidden."""
        rel, size, mtime = self.list[index]
        end, problem = writer.size + length, None
        try:
            with open(self.locate(self.tops, rel), "rb") as f:
                info = os.fstat(f.fileno())
                if (info.st_size, info.st_mtime_ns) != (size, mtime):
                    problem = "changed during the transfer"
                f.seek(offset)
                while writer.size < end:
                    block = f.read(min(4 << 20, end - writer.size))
                    if not block:
                        problem = "changed during the transfer"
                        break
                    writer.write(block)
        except OSError as e:
            problem = brief(e)
        while writer.size < end:
            writer.write(bytes(min(4 << 20, end - writer.size)))
        return problem

    def report(self):
        done = 0
        if self.layout:
            with self.lock:
                done = sum(self.layout.length(k) for k in self.have | self.sent.keys()
                           if k < self.layout.count)
        try:
            if self.layout:
                done += sum(self.rc.moving(self.id).values())
            name = f"res/{self.id}.s{int(time.time() * 1000):013d}.json"
            self.rc.put_json(name, {
                "run": self.run_id, "t": time.monotonic(), "phase": self.phase,
                "files": self.files, "bytes": self.bytes, "up": min(done, self.bytes),
                "sig": self.sig, "error": self.error})
            old, self.status_name = self.status_name, name
            if old:
                self.rc.delete(old)
        except RelayError as e:
            log.warning("status: %s", e)

    def retry(self, action):
        for wait in (2, 5, 15, 30, 60, None):
            try:
                return action()
            except RelayError:
                if wait is None:
                    raise
                if self.cancel.wait(wait):
                    raise Cancelled from None


def cleanup(rc, job, forget):
    """Clears a stopped transfer from Drive; forget also drops the saved file list."""
    try:
        rc.purge_job(job)
        for name in rc.list("res"):
            if name.startswith(f"{job}."):
                rc.delete(f"res/{name}")
    except RelayError as e:
        log.warning("cleanup %s: %s", job, e)
    if forget:
        (DATA / "jobs" / f"{job}.json.gz").unlink(missing_ok=True)


class Agent:
    def __init__(self, rc, roots, part_size=relay.PART_SIZE):
        self.rc, self.shares, self.part_size = rc, Shares(roots), part_size
        self.jobs, self.seen, self.halt = {}, set(), threading.Event()

    def serve(self):
        for folder in ("req", "res", "data"):
            self.rc.mkdir(folder)
        for name in self.rc.list("req"):  # nobody waits for old requests any more
            if relay.request_age(name.removesuffix(".json")) > 120:
                self.rc.delete(f"req/{name}")
        log.info("ready, sharing %s", ", ".join(self.shares.roots))
        busy_until, stop_file = time.monotonic() + 600, DATA / "stop"
        while not self.halt.is_set() and not stop_file.exists():
            try:
                names = sorted(self.rc.list("req"))
                for name in names:
                    self.take(name)
                if names or any(j.is_alive() for j in self.jobs.values()):
                    busy_until = time.monotonic() + 600
            except RelayError as e:
                log.warning("poll: %s", e)
                self.halt.wait(10)
            self.halt.wait(1 if time.monotonic() < busy_until else 5)
        for job in self.jobs.values():
            job.cancel.set()
        for job in self.jobs.values():
            job.join(30)
        log.info("stopped")

    def take(self, name):
        rid = name.removesuffix(".json")
        if not relay.REQ_RE.match(rid):
            return
        if rid in self.seen:
            self.rc.delete(f"req/{name}")
            return
        message = self.rc.get_json(f"req/{name}")
        self.seen.add(rid)
        self.answer(rid, message)
        self.rc.delete(f"req/{name}")

    def answer(self, rid, message):
        op = message.get("op")
        log.info("request %s", op)
        if op in ("pull", "stop", "finish"):
            if relay.JOB_RE.match(str(message.get("job"))):
                getattr(self, op)(message)
            return
        try:
            if op == "hello":
                reply = {"computer": os.environ.get("COMPUTERNAME", "remote"),
                         "version": relay.VERSION, "roots": self.shares.describe(),
                         "folders": self.shares.list_ahead(self.shares.roots)}
            elif op == "list":
                path = self.shares.check(message["path"])
                self.shares.list(path)  # raises when this folder itself can't be opened
                reply = {"path": path, "folders": self.shares.list_ahead([path])}
            else:
                raise ValueError(f"unknown request {op}")
            reply["ok"] = True
        except (OSError, ValueError, KeyError) as e:
            reply = {"ok": False, "error": brief(e)}
        self.rc.put_json(f"res/{rid}.json", reply)

    def pull(self, message):
        job = self.jobs.get(message["job"])
        if job and job.is_alive() and not job.cancel.is_set():
            job.update(message)
            return
        if job:
            job.join(60)
        job = self.jobs[message["job"]] = Job(self.rc, self.shares, message, self.part_size)
        job.start()

    def stop(self, message, forget=False):
        job = self.jobs.get(message["job"])
        if job and job.is_alive():
            job.forget = forget
            job.cancel.set()
        else:
            threading.Thread(target=cleanup, args=(self.rc, message["job"], forget)).start()

    def finish(self, message):
        self.stop(message, forget=True)


# ---------------------------------------------------------------- command line

def single_instance():
    """Returns an open, locked file, or None when an agent is already running."""
    import msvcrt
    handle = open(DATA / "agent.lock", "a+")
    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return handle
    except OSError:
        handle.close()
        return None


def settings():
    try:
        return json.loads((DATA / "settings.json").read_text())
    except FileNotFoundError:
        raise SystemExit("Not paired yet. Run: python agent.py pair") from None


def connect():
    return relay.Rclone(f"ghsync:{settings()['folder']}", DATA / "tmp", DATA / "rclone.conf")


def cmd_pair():
    print("Paste the pairing code from the GUI on your own computer (it stays invisible), then Enter.")
    client_id, client_secret, token, folder = relay.unpack_pairing(getpass.getpass("Pairing code: "))
    (DATA / "rclone.conf").write_text(relay.drive_config(client_id, client_secret, token))
    (DATA / "settings.json").write_text(json.dumps({"folder": folder}))
    cmd_check()


def cmd_check():
    rc = connect()
    try:
        rc.mkdir("req")
        rc.list("req")
        print("OK: Google Drive answers.")
    finally:
        rc.close()


def cmd_run(roots):
    lock = single_instance()
    if not lock:
        raise SystemExit("The agent is already running.")
    handler = logging.handlers.RotatingFileHandler(DATA / "agent.log", maxBytes=1 << 20,
                                                   backupCount=1, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(message)s")
    (DATA / "stop").unlink(missing_ok=True)
    shutil.rmtree(DATA / "tmp", ignore_errors=True)
    rc = connect()
    try:
        while True:
            try:
                return Agent(rc, roots).serve()
            except RelayError as e:
                log.warning("start: %s", e)
                if (DATA / "stop").exists():
                    return
                time.sleep(15)
    except Exception:
        log.exception("agent crashed")
        raise
    finally:
        rc.close()


def cmd_start(roots):
    settings()
    command = [sys.executable, str(Path(__file__).resolve()), "run", "--roots", *roots]
    base = relay.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   cwd=Path(__file__).resolve().parent, close_fds=True)
    try:  # leave the calling shell's job, so the agent survives when that shell closes
        subprocess.Popen(command, creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except OSError:
        subprocess.Popen(command, creationflags=base, **options)
    time.sleep(6)
    cmd_status()


def cmd_status():
    lock = single_instance()
    print("The agent is NOT running." if lock else "The agent is running.")
    if lock:
        lock.close()
    try:
        print("".join((DATA / "agent.log").read_text("utf-8").splitlines(keepends=True)[-8:]))
    except FileNotFoundError:
        pass


def cmd_stop():
    (DATA / "stop").touch()
    for _ in range(45):
        lock = single_instance()
        if lock:
            lock.close()
            (DATA / "stop").unlink(missing_ok=True)
            print("The agent has stopped.")
            return
        time.sleep(1)
    print("The agent has not stopped yet; see agent_data\\agent.log.")


def main():
    parser = argparse.ArgumentParser(description="GitHub sync: agent for the remote computer")
    parser.add_argument("command", choices=["pair", "check", "start", "run", "status", "stop"])
    parser.add_argument("--roots", nargs="+", default=["D"], help="drives or folders to share (default: D)")
    args = parser.parse_args()
    DATA.mkdir(parents=True, exist_ok=True)
    command = globals()[f"cmd_{args.command}"]
    try:
        command(args.roots) if args.command in ("start", "run") else command()
    except RelayError as e:
        raise SystemExit(f"Error: {e}") from None


if __name__ == "__main__":
    main()
