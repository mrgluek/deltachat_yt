"""Test helpers: a fake `yt-dlp` executable and a small generated workload.

The fake is a real program found through PATH, so it works with any version of bot.py (the old
code and the fixed code both start "yt-dlp" as a subprocess). Its behaviour comes from a
config.json next to the script, because the fixed bot passes only an allowlisted environment to
its tools. Everything it does is appended to log.jsonl.
"""
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

SCRIPT = r'''#!{python}
import json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
cfg = json.load(open(os.path.join(here, "config.json")))
argv = sys.argv[1:]

def log(**kw):
    kw.update(pid=os.getpid(), t=time.time())
    with open(os.path.join(here, "log.jsonl"), "a") as f:
        f.write(json.dumps(kw) + "\n")

def out_dir():
    if "-o" in argv:
        return os.path.dirname(argv[argv.index("-o") + 1])
    return None

log(ev="start", argv=argv, env_keys=sorted(os.environ))
mode = cfg.get("mode", "info")
if cfg.get("sleep"):
    time.sleep(cfg["sleep"])
if mode == "child":
    child = subprocess.Popen(["sleep", "60"])
    log(ev="child", child_pid=child.pid)
    time.sleep(60)
elif mode == "flood":
    d = out_dir()
    block = b"x" * (1024 * 1024)
    with open(os.path.join(d, "flood.part"), "wb") as f:
        for _ in range(cfg.get("mb", 50)):
            f.write(block)
            f.flush()
            time.sleep(cfg.get("pause", 0.2))
    time.sleep(60)
elif mode == "error":
    sys.stderr.write(cfg.get("stderr", "ERROR: failed"))
    log(ev="end")
    sys.exit(1)
elif mode == "download":
    d = out_dir()
    path = os.path.join(d, argv[argv.index("-o") + 1].rsplit("/", 1)[-1].replace("%(ext)s", "mp4"))
    with open(path, "wb") as f:
        f.write(b"\0" * cfg.get("size", 1000))
    print(json.dumps({"_filename": path, "title": "t", "duration": 10}))
    log(ev="end")
    sys.exit(0)
else:
    print(json.dumps(cfg.get("info", {"id": "x", "title": "Title", "duration": 100, "thumbnail": cfg.get("thumbnail"), "formats": []})))
log(ev="end")
'''


class FakeYtDlp:
    def __init__(self, **config):
        self.dir = tempfile.mkdtemp(prefix="fake_ytdlp_")
        self.path = os.path.join(self.dir, "yt-dlp")
        with open(self.path, "w") as f:
            f.write(SCRIPT.replace("{python}", sys.executable))
        os.chmod(self.path, os.stat(self.path).st_mode | stat.S_IEXEC)
        self.configure(**config)
        self._old_path = None

    def configure(self, **config):
        with open(os.path.join(self.dir, "config.json"), "w") as f:
            json.dump(config, f)

    def __enter__(self):
        self._old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = self.dir + os.pathsep + self._old_path
        return self

    def __exit__(self, *exc):
        os.environ["PATH"] = self._old_path
        shutil.rmtree(self.dir, ignore_errors=True)

    def events(self):
        try:
            with open(os.path.join(self.dir, "log.jsonl")) as f:
                return [json.loads(line) for line in f if line.strip()]
        except FileNotFoundError:
            return []

    def starts(self):
        return [e for e in self.events() if e["ev"] == "start"]

    def peak_concurrency(self):
        """Most fake yt-dlp processes alive at the same moment (from start/end log lines)."""
        marks = []
        for e in self.events():
            if e["ev"] == "start":
                marks.append((e["t"], 1))
            elif e["ev"] == "end":
                marks.append((e["t"], -1))
        peak = cur = 0
        for _, d in sorted(marks):
            cur += d
            peak = max(peak, cur)
        return peak


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie is dead for our purposes
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        import subprocess
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(out) and not out.startswith("Z")


def wait_until(predicate, timeout=10.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


def make_event(msg_id, text, chat_id=42, from_id=10):
    msg = MagicMock()
    msg.id = msg_id
    msg.text = text
    msg.chat_id = chat_id
    msg.from_id = from_id
    msg.is_info = False
    msg.is_bot = False
    event = MagicMock()
    event.msg = msg
    return event


def video_id(n: int) -> str:
    """A distinct valid 11-character YouTube id."""
    return f"vid{n:08d}"[:11]


_msg_ids = iter(range(10_000, 10**9))


def run_link_flood(bot, n_messages=100, users=1, chats=1, fake_sleep=0.05, join_timeout=120, same_link=False):
    """Send n_messages messages that each hold a different YouTube link and wait for every thread the
    bot started. Returns what it cost. Works with the old and the fixed bot.py."""
    import database
    tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp_db.close()
    database.DB_PATH = tmp_db.name
    database.init_db()
    counts = {"thumbnails": 0, "sent": 0, "comment_lookups": 0}
    lock = threading.Lock()

    def fake_thumb(url, safe_id):
        with lock:
            counts["thumbnails"] += 1
        return None

    def fake_send(*a, **k):
        with lock:
            counts["sent"] += 1
        return 1

    def fake_comments(*a, **k):
        with lock:
            counts["comment_lookups"] += 1
        return []

    bot_obj = MagicMock()
    before = set(threading.enumerate())
    cpu0 = time.process_time()
    wall0 = time.time()
    with FakeYtDlp(mode="info", sleep=fake_sleep,
                   info={"id": "x", "title": "Song", "duration": 200, "thumbnail": "https://i.ytimg.com/vi/x/hq.jpg", "formats": []}) as fake, \
            patch.object(bot, "_download_thumbnail", side_effect=fake_thumb), \
            patch.object(bot, "_send", side_effect=fake_send), \
            patch.object(bot, "_react"), \
            patch.object(bot, "_is_dc_admin", return_value=False), \
            patch.object(bot, "_extract_chapters_from_comments", side_effect=fake_comments), \
            patch.object(bot, "dc_accid", 1):
        for i in range(n_messages):
            ev = make_event(next(_msg_ids), f"look https://youtu.be/{video_id(0 if same_link else i)}", chat_id=100 + (i % chats), from_id=10 + (i % users))
            bot.on_new_message(bot_obj, 1, ev)
        new_threads = [t for t in threading.enumerate() if t not in before]
        for t in new_threads:
            t.join(join_timeout)
        starts = fake.starts()
        result = {
            "messages": n_messages,
            "ytdlp_processes": len(starts),
            "peak_concurrent_ytdlp": fake.peak_concurrency(),
            "threads_started": len(new_threads),
            "thumbnail_fetches": counts["thumbnails"],
            "comment_lookups": counts["comment_lookups"],
            "replies_sent": counts["sent"],
            "bot_cpu_seconds": round(time.process_time() - cpu0, 3),
            "wall_seconds": round(time.time() - wall0, 2),
            "unfinished_threads": sum(1 for t in new_threads if t.is_alive()),
        }
    return result
