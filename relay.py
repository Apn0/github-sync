"""Shared by both computers: the Google Drive relay (through rclone) and the part format.

Folder on Google Drive (default "GitHubSync"):
    req/<id>.json            local GUI -> remote agent
    res/<id>.json            remote agent -> local GUI
    res/<job>.s<time>.json   live state of a transfer; always a new file, because replacing a
                             file while the other side reads it looks like corruption
    res/<job>.manifest.gz    file list of a transfer
    data/<job>/p0000000.bin  file data, deleted as soon as it has arrived
"""
import base64
import bisect
import ctypes
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

VERSION = "1.0"
DEFAULT_FOLDER = "GitHubSync"
PART_SIZE = 63 * 1024 * 1024  # plus its trailer this fits one 64 MiB Drive upload chunk
WORKERS = 4                   # parts moved at the same time
WINDOW = 8                    # most parts waiting on Drive, so at most about 0.5 GB
JOB_RE = re.compile(r"^j[0-9a-f]{16}$")
REQ_RE = re.compile(r"^r[0-9a-f]{20}$")
PART_RE = re.compile(r"^p(\d{7})\.bin$")
MAGIC = b"GHSYNC01"
CREATE_NO_WINDOW = 0x08000000


class RelayError(Exception):
    """Google Drive or rclone refused or failed; usually worth a retry."""


class NotFound(RelayError):
    pass


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- small helpers

def new_job_id():
    return "j" + secrets.token_hex(8)


def new_request_id():
    """Sorts by time, so the agent handles requests in the order they were made."""
    return f"r{int(time.time() * 1000):012x}{secrets.token_hex(4)}"


def request_age(rid):
    """Seconds since the request was made (by the clock of the computer that made it)."""
    return time.time() - int(rid[1:13], 16) / 1000 if REQ_RE.match(rid) else float("inf")


def brief(error):
    """One short line for a log or the window."""
    text = (error.strerror if isinstance(error, OSError) else None) or str(error)
    return text.splitlines()[0][:100] if text else type(error).__name__


def part_name(k):
    return f"p{k:07d}.bin"


def long_path(path):
    """Windows form without the 260 character limit."""
    path = os.path.abspath(path)
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def to_ranges(numbers):
    out = []
    for n in sorted(numbers):
        if out and out[-1][1] == n - 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return out


def from_ranges(ranges):
    return {n for a, b in ranges for n in range(int(a), int(b) + 1)}


def keep_awake(on):
    """Stops Windows from sleeping while a transfer runs (per thread)."""
    if os.name == "nt":
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if on else 0x80000000)


def find_rclone():
    found = shutil.which("rclone")
    if found:
        return found
    link = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Links/rclone.exe"
    if link.is_file():
        return str(link)
    raise RelayError("rclone is not installed (winget install -e --id Rclone.Rclone)")


# ---------------------------------------------------------------- part format

class Layout:
    """Sees all files as one long stream and cuts it into equal parts.

    Part numbers follow from the file list alone, so a transfer can resume anywhere,
    and many small files share one part instead of costing one Drive upload each.
    """

    def __init__(self, sizes, part_size):
        self.sizes, self.part_size = sizes, part_size
        self.starts, pos = [], 0
        for size in sizes:
            self.starts.append(pos)
            pos += size
        self.total = pos
        self.count = -(-pos // part_size)

    def length(self, k):
        return min(self.part_size, self.total - k * self.part_size)

    def pieces(self, k):
        """Yields (file index, offset in that file, length) for part k."""
        begin = k * self.part_size
        end = begin + self.length(k)
        i = bisect.bisect_right(self.starts, begin) - 1
        while i < len(self.sizes) and self.starts[i] < end:
            lo = max(begin, self.starts[i])
            hi = min(end, self.starts[i] + self.sizes[i])
            if hi > lo:
                yield i, lo - self.starts[i], hi - lo
            i += 1


class PartWriter:
    """Payload, then a JSON trailer with a checksum and any files that failed to read."""

    def __init__(self, path):
        self.file = open(path, "wb")
        self.hash = hashlib.blake2b(digest_size=32)
        self.size = 0

    def write(self, data):
        self.file.write(data)
        self.hash.update(data)
        self.size += len(data)

    def close(self, k, errors):
        trailer = json.dumps({"k": k, "size": self.size, "hash": self.hash.hexdigest(),
                              "errors": errors}).encode()
        self.file.write(trailer + struct.pack(">I8s", len(trailer), MAGIC))
        self.file.close()


def check_part(path, k, expected_size):
    """Verifies a received part and returns its [[file index, reason], ...] errors."""
    with open(path, "rb") as f:
        try:
            f.seek(-12, os.SEEK_END)
            length, magic = struct.unpack(">I8s", f.read(12))
            if magic != MAGIC:
                raise ValueError
            f.seek(-12 - length, os.SEEK_END)
            payload = f.tell()
            trailer = json.loads(f.read(length))
        except (OSError, ValueError, struct.error):
            raise RelayError(f"part {k} arrived damaged") from None
        f.seek(0)
        digest, left = hashlib.blake2b(digest_size=32), payload
        while left:
            block = f.read(min(4 << 20, left))
            if not block:
                break
            digest.update(block)
            left -= len(block)
    if (trailer["k"], trailer["size"], trailer["hash"]) != (k, payload, digest.hexdigest()) \
            or payload != expected_size:
        raise RelayError(f"part {k} failed its checksum")
    return trailer["errors"]


# ---------------------------------------------------------------- rclone daemon

def _die_with_parent(proc):
    """Puts rclone in a Windows job, so it can never outlive this program."""
    if os.name != "nt":
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = ctypes.c_void_p

    class Limits(ctypes.Structure):
        _fields_ = [("times", ctypes.c_int64 * 2), ("flags", ctypes.c_uint32),
                    ("ws", ctypes.c_size_t * 2), ("active", ctypes.c_uint32),
                    ("affinity", ctypes.c_size_t), ("prio", ctypes.c_uint32),
                    ("sched", ctypes.c_uint32), ("io", ctypes.c_uint64 * 6),
                    ("mem", ctypes.c_size_t * 4)]

    job = ctypes.c_void_p(k32.CreateJobObjectW(None, None))
    info = Limits()
    info.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    k32.AssignProcessToJobObject(job, ctypes.c_void_p(int(proc._handle)))
    return job


class Rclone:
    """A private rclone daemon on 127.0.0.1 with a random password, plus the few calls we need."""

    def __init__(self, fs, tmp, config=None):
        self.fs, self.config = fs, config
        self.tmp = Path(tmp)
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.proc = self.job = None
        self.closed = False
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def start(self):
        with self.lock:
            if self.closed:
                raise Cancelled
            if self.proc and self.proc.poll() is None:
                return
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            user, password = secrets.token_hex(8), secrets.token_hex(24)
            env = {**os.environ, "RCLONE_RC_USER": user, "RCLONE_RC_PASS": password}
            if self.config:
                env["RCLONE_CONFIG"] = str(self.config)
            self.log = self.tmp / "rclone.log"
            self.proc = subprocess.Popen(
                [find_rclone(), "rcd", "--rc-addr", f"127.0.0.1:{port}",
                 "--drive-use-trash=false", "--drive-chunk-size", "64M",
                 "--timeout", "60s", "--contimeout", "15s",
                 "--log-file", str(self.log), "--log-level", "NOTICE"],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
            self.job = _die_with_parent(self.proc)
            self.url = f"http://127.0.0.1:{port}/"
            self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
            for _ in range(100):
                if self.proc.poll() is not None:
                    break
                try:
                    self._post("rc/noop", {}, 5)
                    return
                except RelayError:
                    time.sleep(0.1)
            raise RelayError(f"rclone did not start; see {self.log}")

    def close(self):
        self.closed = True
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                self.proc.wait(10)

    def _post(self, command, params, timeout):
        request = urllib.request.Request(
            self.url + command, json.dumps(params).encode(),
            {"Content-Type": "application/json", "Authorization": self.auth})
        try:
            with self.opener.open(request, timeout=timeout) as reply:
                return json.load(reply)
        except urllib.error.HTTPError as e:
            with e:
                body = e.read().decode("utf-8", "replace")
            try:
                body = json.loads(body).get("error", body)
            except ValueError:
                pass
            raise (NotFound if "not found" in body.lower() else RelayError)(body) from None
        except (OSError, ValueError) as e:
            raise RelayError(f"rclone: {e}") from None

    def call(self, command, timeout=150, **params):
        if self.closed:
            raise Cancelled
        if self.proc is None or self.proc.poll() is not None:
            self.start()
        return self._post(command, params, timeout)

    def list(self, folder):
        """{name: size} of the files in a relay folder; empty when it does not exist."""
        try:
            reply = self.call("operations/list", fs=self.fs, remote=folder,
                              opt={"filesOnly": True, "noModTime": True, "noMimeType": True})
        except NotFound:
            return {}
        return {item["Name"]: item["Size"] for item in reply["list"] or []}

    def mkdir(self, folder):
        self.call("operations/mkdir", fs=self.fs, remote=folder)

    def delete(self, name):
        try:
            self.call("operations/deletefile", fs=self.fs, remote=name)
        except NotFound:
            pass

    def purge_job(self, job):
        """Removes one transfer's data folder. Takes nothing but a job id, on purpose."""
        if not JOB_RE.match(job):
            raise ValueError(job)
        try:
            self.call("operations/purge", fs=self.fs, remote=f"data/{job}")
        except NotFound:
            pass

    def copy(self, src_fs, src, dst_fs, dst, group, cancel):
        """Copies one file and returns when it is done; stops early when cancel is set."""
        jobid = self.call("operations/copyfile", srcFs=str(src_fs), srcRemote=src,
                          dstFs=str(dst_fs), dstRemote=dst, _async=True, _group=group)["jobid"]
        while True:
            if cancel.wait(0.25):
                try:
                    self.call("job/stop", jobid=jobid)
                except RelayError:
                    pass
                raise Cancelled
            state = self.call("job/status", jobid=jobid)
            if state["finished"]:
                if state["success"]:
                    return
                raise RelayError(state["error"])

    def moving(self, group):
        """{file name: bytes moved so far} for the copies now running in this group."""
        reply = self.call("core/stats", group=group)
        return {t["name"].rsplit("/", 1)[-1]: t.get("bytes", 0)
                for t in reply.get("transferring") or []}

    def put_bytes(self, name, data):
        tmp = f"up-{secrets.token_hex(8)}"
        (self.tmp / tmp).write_bytes(data)
        try:
            self.call("operations/copyfile", srcFs=str(self.tmp), srcRemote=tmp,
                      dstFs=self.fs, dstRemote=name)
        finally:
            (self.tmp / tmp).unlink(missing_ok=True)

    def get_bytes(self, name):
        tmp = self.tmp / f"down-{secrets.token_hex(8)}"
        try:
            self.call("operations/copyfile", srcFs=self.fs, srcRemote=name,
                      dstFs=str(self.tmp), dstRemote=tmp.name)
            return tmp.read_bytes()
        except FileNotFoundError:
            raise NotFound(name) from None
        finally:
            tmp.unlink(missing_ok=True)

    def put_json(self, name, value, packed=False):
        data = json.dumps(value, ensure_ascii=False).encode("utf-8", "surrogatepass")
        self.put_bytes(name, gzip.compress(data) if packed else data)

    def get_json(self, name, packed=False):
        data = self.get_bytes(name)
        try:
            data = gzip.decompress(data) if packed else data
            return json.loads(data.decode("utf-8", "surrogatepass"))
        except (OSError, EOFError, ValueError):
            raise RelayError(f"{name} arrived damaged") from None


# ---------------------------------------------------------------- pairing code

def pack_pairing(client_id, client_secret, refresh_token, folder):
    raw = json.dumps([client_id, client_secret, refresh_token, folder]).encode()
    return "GHS1." + base64.urlsafe_b64encode(hashlib.sha256(raw).digest()[:4] + raw).decode()


def unpack_pairing(code):
    code = "".join(code.split())
    try:
        if not code.startswith("GHS1."):
            raise ValueError
        blob = base64.urlsafe_b64decode(code[5:])
        if hashlib.sha256(blob[4:]).digest()[:4] != blob[:4]:
            raise ValueError
        client_id, client_secret, refresh_token, folder = json.loads(blob[4:])
    except ValueError:
        raise RelayError("That is not a complete pairing code. Copy it again.") from None
    return client_id, client_secret, refresh_token, folder


def drive_config(client_id, client_secret, refresh_token):
    """rclone.conf text; the token is marked expired, so rclone fetches a fresh one itself."""
    token = {"access_token": "expired", "token_type": "Bearer",
             "refresh_token": refresh_token, "expiry": "2000-01-01T00:00:00Z"}
    return ("[ghsync]\ntype = drive\n"
            f"client_id = {client_id}\nclient_secret = {client_secret}\n"
            f"scope = drive.file\ntoken = {json.dumps(token)}\n")
