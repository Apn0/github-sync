"""Tests with a local folder in place of Google Drive.  Run: python -m unittest discover tests -v"""
import msvcrt
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="ghsync-test-"))
os.environ["GHSYNC_HOME"] = str(WORK / "home")
os.environ["GHSYNC_AGENT_DATA"] = str(WORK / "agent")

import agent
import receiver
import relay

PART = 256 * 1024


def tearDownModule():
    shutil.rmtree("\\\\?\\" + str(WORK), ignore_errors=True)


class Formats(unittest.TestCase):
    def test_parts_cover_every_byte_once(self):
        sizes = [0, 10, 0, 0, 25, 1, 0, 64, 7, 0]
        layout = relay.Layout(sizes, 16)
        seen = {i: [] for i in range(len(sizes))}
        for k in range(layout.count):
            pieces = list(layout.pieces(k))
            self.assertEqual(sum(p[2] for p in pieces), layout.length(k))
            for index, offset, length in pieces:
                seen[index] += range(offset, offset + length)
        self.assertEqual([len(v) for v in seen.values()], sizes)
        self.assertTrue(all(v == sorted(set(v)) for v in seen.values()))
        self.assertEqual(relay.Layout([], 16).count, 0)

    def test_damaged_part_is_refused(self):
        path = WORK / "part"
        writer = relay.PartWriter(path)
        writer.write(b"x" * 5000)
        writer.close(3, [[1, "why"]])
        self.assertEqual(relay.check_part(path, 3, 5000), [[1, "why"]])
        data = bytearray(path.read_bytes())
        data[100] ^= 1
        path.write_bytes(data)
        for bad in (path.read_bytes(), b"", data[:4000]):
            path.write_bytes(bad)
            with self.assertRaises(relay.RelayError):
                relay.check_part(path, 3, 5000)

    def test_pairing_code(self):
        code = relay.pack_pairing("id", "secret", "token", "Folder")
        self.assertEqual(relay.unpack_pairing(f" {code[:20]}\n{code[20:]} "), ("id", "secret", "token", "Folder"))
        for bad in ("", code[:-6], code.replace("GHS1", "GHS2"), "hello"):
            with self.assertRaises(relay.RelayError):
                relay.unpack_pairing(bad)

    def test_ranges(self):
        self.assertEqual(relay.to_ranges({5, 1, 2, 3}), [[1, 3], [5, 5]])
        self.assertEqual(relay.from_ranges([[1, 3], [5, 5]]), {1, 2, 3, 5})

    def test_only_shared_folders_can_be_read(self):
        inside, outside = WORK / "share", WORK / "share-secret"
        inside.mkdir(), outside.mkdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(inside / "jump"), str(outside)],
                       check=True, capture_output=True)
        shares = agent.Shares([str(inside)])
        self.assertEqual(shares.check(str(inside)), str(inside))
        for bad in (outside, inside / "..", inside / ".." / "share-secret", inside / "jump", "C:\\Windows"):
            with self.assertRaises(PermissionError):
                shares.check(str(bad))
        self.assertEqual(shares.list(str(inside)), [])  # the junction is not offered
        self.assertEqual(agent.Shares(["D"]).roots, ["D:\\"])
        self.assertEqual(agent.Shares(['d:"']).roots, ["D:\\"])

    def test_unsafe_file_list_is_refused(self):
        good = {"dirs": ["a"], "files": [["a/b", 1, 0]], "part": PART}
        receiver.check_manifest(good)
        for name in ("../x", "a/../../x", "C:/x", "/x", "a\\..\\x", "a//x", ""):
            with self.assertRaises(relay.RelayError):
                receiver.check_manifest({**good, "files": [[name, 1, 0]]})


class Session:
    """One relay folder with an agent on one side and a client on the other."""

    def __init__(self, name):
        self.base = WORK / name
        self.source, self.dest, self.drive = (self.base / d for d in ("source", "dest", "drive"))
        for folder in (self.source, self.dest, self.drive):
            folder.mkdir(parents=True)
        self.rc = relay.Rclone(str(self.drive), self.base / "tmp-gui")
        self.start_agent()

    def start_agent(self):
        self.agent_rc = relay.Rclone(str(self.drive), self.base / "tmp-agent")
        self.agent = agent.Agent(self.agent_rc, [str(self.source)], PART)
        self.thread = threading.Thread(target=self.agent.serve, daemon=True)
        self.thread.start()
        while not (self.drive / "data").exists():
            time.sleep(0.1)

    def stop_agent(self):
        self.agent.halt.set()
        self.thread.join(40)
        self.agent_rc.close()

    def close(self):
        self.stop_agent()
        self.rc.close()

    def left_on_drive(self):
        return [str(p.relative_to(self.drive)) for p in self.drive.rglob("*") if p.is_file()]


def wait_for(test, seconds=60):
    deadline = time.monotonic() + seconds
    while not test():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.05)


def snapshot(folder):
    out = {}
    for path in Path("\\\\?\\" + str(folder)).rglob("*"):
        rel = str(path)[len("\\\\?\\" + str(folder)):]
        out[rel] = None if path.is_dir() else (path.read_bytes(), path.stat().st_mtime_ns)
    return out


class WholeFolder(unittest.TestCase):
    def test_folder_arrives_identical(self):
        s = Session("folder")
        try:
            top = s.source / "Prójects ünï 日本"
            deep = top / ("d" * 90) / ("e" * 90) / ("f" * 90)
            os.makedirs("\\\\?\\" + str(deep))
            (top / "empty dir").mkdir()
            rng = random.Random(1)
            (top / "big.bin").write_bytes(rng.randbytes(PART * 5 + 123))
            (top / "empty.txt").touch()
            for i in range(150):
                (top / f"small {i}.dat").write_bytes(rng.randbytes(rng.randrange(6000)))
            with open("\\\\?\\" + str(deep / "far away.txt"), "wb") as f:
                f.write(b"long path")
            os.utime(top / "big.bin", ns=(1_500_000_000_123_456_700,) * 2)
            (top / "locked.db").write_bytes(b"q" * 5000)
            (s.dest / top.name).mkdir()  # already there: must stay untouched

            remote = receiver.Remote(s.rc)
            self.assertEqual(remote.ask("hello")["roots"][0]["path"], str(s.source))
            listing = remote.ask("list", path=str(s.source))
            self.assertEqual([e[:2] for e in listing["folders"][str(s.source)]], [[top.name, True]])
            self.assertIn(["big.bin", False, PART * 5 + 123],
                          [e[:3] for e in listing["folders"][str(top)]])  # looked ahead
            with self.assertRaisesRegex(relay.RelayError, "not shared"):
                remote.ask("list", path="C:\\Windows")

            expected = snapshot(top)
            del expected["\\locked.db"]
            with open(top / "locked.db", "r+b") as held:
                msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 5000)
                job = receiver.Transfer(s.rc, [str(top)], str(s.dest))
                job.start()
                job.join(90)
                held.seek(0)
                msvcrt.locking(held.fileno(), msvcrt.LK_UNLCK, 5000)
            self.assertEqual((job.phase, job.message), ("done", ""))
            self.assertEqual(snapshot(s.dest / f"{top.name} (2)"), expected)
            self.assertEqual(snapshot(s.dest / top.name), {})
            self.assertEqual([m[0] for m in job.skipped], [f"{top.name}/locked.db"])
            self.assertIn("locked.db", Path(job.report_path).read_text("utf-8"))
            wait_for(lambda: not s.left_on_drive())
            self.assertEqual(receiver.Transfer.unfinished(s.rc), [])
        finally:
            s.close()


class StopAndResume(unittest.TestCase):
    def test_resume_after_both_sides_restarted(self):
        s = Session("resume")
        try:
            data = random.Random(2).randbytes(PART * 40 + 77)
            (s.source / "movie.mkv").write_bytes(data)
            (s.dest / "movie.mkv").write_bytes(b"mine")
            job = receiver.Transfer(s.rc, [str(s.source / "movie.mkv")], str(s.dest))
            job.start()
            wait_for(lambda: len(job.done) >= 3)
            job.cancel.set()
            job.join(30)
            self.assertEqual(job.phase, "stopped")
            had = len(job.done)
            self.assertLess(had, job.layout.count)
            self.assertFalse((s.dest / "movie (2).mkv").exists())
            wait_for(lambda: not s.left_on_drive())
            s.stop_agent()
            s.start_agent()

            [saved] = [j for j in receiver.Transfer.unfinished(s.rc) if j.id == job.id]
            self.assertEqual(len(saved.done), had)
            job = saved.again()
            job.start()
            job.join(90)
            self.assertEqual((job.phase, job.message), ("done", ""))
            self.assertEqual((s.dest / "movie (2).mkv").read_bytes(), data)
            self.assertEqual((s.dest / "movie.mkv").read_bytes(), b"mine")
            self.assertEqual(sorted(p.name for p in s.dest.iterdir()), ["movie (2).mkv", "movie.mkv"])
        finally:
            s.close()


class AgentDies(unittest.TestCase):
    def test_transfer_continues_when_the_agent_comes_back(self):
        s = Session("dies")
        try:
            data = random.Random(3).randbytes(PART * 40)
            (s.source / "disk.img").write_bytes(data)
            job = receiver.Transfer(s.rc, [str(s.source / "disk.img")], str(s.dest))
            job.start()
            wait_for(lambda: len(job.done) >= 3)
            s.agent_rc.proc.kill()  # rclone crashes on the remote computer; it must be restarted
            job.join(110)
            self.assertEqual((job.phase, job.message), ("done", ""))
            self.assertEqual((s.dest / "disk.img").read_bytes(), data)
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
