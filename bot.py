import asyncio
import collections
import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
import contextlib
import contextvars
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
import urllib.parse
import hashlib
import ipaddress
import glob
import secrets
import signal
import socket

from deltachat2 import events, types as dc_types, MsgData, EventType
from deltachat2.events import RawEvent
from deltabot_cli import BotCli

import database
import dc_fingerprint
import netsafe
import transports_view

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("yt_bot")

VERSION = "1.19.4"
# Attachments over 64 KB are not downloaded automatically. Not 1 byte: the core then also defers
# every plain text message (commands, links) to a one-by-one "download later", which delays replies.
DOWNLOAD_LIMIT = 65536

dc_cli = BotCli("ytbot")

# Global references
dc_bot_instance = None
dc_accid = None

# Delta Chat constants
DC_CONTACT_ID_SELF = 1

# Rate limiting: {from_id: last_request_timestamp}
_user_rate_limits: dict[int, float] = {}
_user_rate_limits_lock = threading.Lock()
RATE_LIMIT_SECONDS = 60

ANTI_SPAM_SECONDS = 600  # 10 minutes

# Cache settings
CACHE_DIR = os.path.join("data", "cache")
CACHE_MAX_SIZE = 2 * 1024 * 1024 * 1024  # 2 GB
MAX_CACHE_SIZE = CACHE_MAX_SIZE  # Backward compatibility alias
CACHE_MAX_AGE = 86400  # 24 hours
THUMB_CACHE_DIR = os.path.join("data", "thumbnails")
os.makedirs(THUMB_CACHE_DIR, exist_ok=True)

# One limit for every yt-dlp run (downloads and info fetches) and one for local ffmpeg runs. Each
# download runs on its own thread with its own event loop, so these must be threading primitives:
# an asyncio.Semaphore binds to the first loop that has to wait on it and then breaks every other
# thread (audit finding H1).
try:
    MAX_CONCURRENT_YTDLP = max(1, int(os.getenv("MAX_CONCURRENT_YTDLP") or 5))
except ValueError:
    MAX_CONCURRENT_YTDLP = 5
MAX_CONCURRENT_FFMPEG = 4
_ytdlp_slots = threading.BoundedSemaphore(MAX_CONCURRENT_YTDLP)
_ffmpeg_slots = threading.BoundedSemaphore(MAX_CONCURRENT_FFMPEG)
_proc_stats_lock = threading.Lock()
_proc_stats = {"ytdlp_active": 0, "ytdlp_peak": 0, "ytdlp_started": 0, "ffmpeg_started": 0, "killed_groups": 0}

# Timeouts and size caps for subprocesses (findings H3, M2, M3)
YTDLP_DOWNLOAD_TIMEOUT = 300
YTDLP_INFO_TIMEOUT = 30
FFMPEG_TIMEOUT = 300
# Downloads through a proxy channel (PROXY, RU_PROXY, backup). yt-dlp's own defaults are a 20 s socket timeout and
# 10 retries (about 2.5 minutes of "read timeout" before the next channel is tried), and a connection that trickles
# data never times out at all, so the bot ends a stalled download itself and moves on to the next channel.
PROXY_SOCKET_TIMEOUT = 15     # seconds without a byte before yt-dlp counts a failed read
PROXY_RETRIES = 3             # yt-dlp --retries / --fragment-retries (default 10)
PROXY_CHUNK_SIZE = "4M"       # YouTube media is read in Range requests of this size (yt-dlp sets none for YouTube)
PROXY_STALL_SECONDS = 60      # no growth of the download directory this long after data started: kill, next channel
SLOT_WAIT_DOWNLOAD = 180      # a download that cannot get a yt-dlp slot in 3 min gives up
SLOT_WAIT_LINK_INFO = 20      # link info is optional: it gives up quickly when the bot is busy
LINK_INFO_BUDGET = 75         # seconds for all fallback attempts of one link info
WATCH_INTERVAL = 1.0
MAX_VIDEO_DIR_BYTES = 200 * 1024 * 1024   # a video run (final file is limited to 50 MB) is killed above this
MAX_AUDIO_SOURCE_MB = 150                 # yt-dlp --max-filesize for audio (final file is limited to 50 MB)
MAX_AUDIO_DIR_BYTES = 300 * 1024 * 1024
MAX_BASE_AUDIO_SECONDS = 4 * 3600         # longest recording a section may be cut from
MAX_BASE_AUDIO_MB = 300
MAX_BASE_AUDIO_DIR_BYTES = 450 * 1024 * 1024
YANDEX_MAX_TRACK_SECONDS = 2 * 3600       # a whole Yandex Music track (sections: MAX_BASE_AUDIO_SECONDS)

# Link auto-info limits (finding H3)
LINK_INFO_USER_LIMIT = (5, 60)    # at most 5 link infos per user per 60 s
LINK_INFO_CHAT_LIMIT = (10, 60)   # and 10 per chat per 60 s
MAX_LINK_INFO_THREADS = 12        # link-info threads alive at once
LINK_INFO_REPEAT_SECONDS = 600    # the same link in the same chat within this time is shown without thumbnail
THUMB_MAX_BYTES = 1024 * 1024
THUMB_CACHE_MAX_BYTES = 100 * 1024 * 1024  # the whole thumbnail directory; the oldest go first
THUMB_CACHE_MAX_FILES = 2000
INFO_CACHE_MAX_ROW_BYTES = 128 * 1024      # a link's stored metadata; a bigger one is not stored
TOOL_MAX_STDOUT_BYTES = 16 * 1024 * 1024   # a tool that prints more is killed (a yt-dlp JSON is far smaller)
TOOL_MAX_STDERR_BYTES = 1024 * 1024        # only the end of stderr is kept
COVER_MAX_BYTES = 2 * 1024 * 1024

# Thread-safe refcounted locks for per-video synchronization
class RefCountLock:
    def __init__(self):
        self.lock = threading.Lock()
        self.refs = 0

_global_lock_mgr = threading.Lock()
_download_locks: dict[str, RefCountLock] = {}

_processed_msg_ids: collections.OrderedDict[str, None] = collections.OrderedDict()
_processed_msg_lock = threading.Lock()

def _is_duplicate_msg(msg_id: int, handler: str) -> bool:
    with _processed_msg_lock:
        key = f"{handler}_{msg_id}"
        if key in _processed_msg_ids:
            return True
        _processed_msg_ids[key] = None
        while len(_processed_msg_ids) > 1000:
            _processed_msg_ids.popitem(last=False)
        return False

@contextlib.contextmanager
def get_download_lock(key: str):
    with _global_lock_mgr:
        if key not in _download_locks:
            _download_locks[key] = RefCountLock()
        ref_lock = _download_locks[key]
        ref_lock.refs += 1
        
    try:
        with ref_lock.lock:
            yield
    finally:
        with _global_lock_mgr:
            ref_lock.refs -= 1
            if ref_lock.refs == 0:
                del _download_locks[key]

# Max duration in seconds
MAX_DURATION_VIDEO = 1800  # 30 minutes
MAX_DURATION_AUDIO = 3600  # 60 minutes
CHUNK_DURATION_VIDEO = 600  # 10 minutes (600 seconds)

# Max file size limit
MAX_FILESIZE_MB = 50
MAX_FILESIZE_BYTES = MAX_FILESIZE_MB * 1024 * 1024

# /yts: save a video into the Jellyfin library (admin only). Its own limits, not the chat ones above.
def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name) or default))
    except ValueError:
        return default

YTS_MAX_HEIGHT = _env_int("YTS_MAX_HEIGHT", 720)
YTS_MAX_BYTES = _env_int("YTS_MAX_BYTES", 2 * 1024 ** 3)          # final file, 2 GB
YTS_MAX_SECONDS = _env_int("YTS_MAX_SECONDS", 3600)               # 1 hour
YTS_MIN_FREE_BYTES = _env_int("YTS_MIN_FREE_GB", 10, minimum=0) * 1024 ** 3   # refuse below this much free space
YTS_DOWNLOAD_TIMEOUT = _env_int("YTS_TIMEOUT_SECONDS", 3600)
# yt-dlp keeps the video stream, the audio stream and the merged file at the same time, so the working
# directory can hold about twice the final size before the streams are deleted.
YTS_MAX_DIR_BYTES = 2 * YTS_MAX_BYTES + 512 * 1024 * 1024
YTS_MAX_THUMB_BYTES = 5 * 1024 * 1024
YTS_MAX_SUB_BYTES = 2 * 1024 * 1024
YTS_MAX_SUBS = 6
# One /yts at a time: it holds a yt-dlp slot for up to an hour and writes several GB to /tmp and to the
# library; a second one is refused, not queued (so no thread waits, and disk checks cannot race).
_yts_run_lock = threading.Lock()

# YouTube URL patterns
YT_URL_RE = re.compile(
    r'(?:https?://)?(?:www\.)?(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)'
    r'([a-zA-Z0-9_-]{11})'
)
YT_ID_RE = re.compile(r'^[a-zA-Z0-9_-]{11}$')
# A video ID or short link hash, safe to use as a file name (always with fullmatch)
PLAIN_ID_RE = re.compile(r'[A-Za-z0-9_-]{11,16}')


# Other Supported Video URLs (PeerTube, Vimeo, VK, Twitter, Reddit, Insta, TikTok, etc.)
SUPPORTED_URL_RE = re.compile(
    r'https?://(?:www\.|m\.)?(?:'
    r'vimeo\.com/|'
    r'vk\.com/video|'
    r'vkvideo\.ru/|'
    r'twitter\.com/|x\.com/|'
    r'reddit\.com/r/|'
    r'instagram\.com/|instagr\.am/|'
    r'tiktok\.com/|'
    r'twitch\.tv/|'
    r'bilibili\.com/|'
    r'rutube\.ru/|'
    r'dzen\.ru/|'
    r'ok\.ru/|'
    r'coub\.com/|'
    r'pinterest\.com/|'
    r'soundcloud\.com/|'
    r'imgur\.com/|'
    r'facebook\.com/|'
    r'music\.yandex\.(?:ru|com|by|kz)/|'
    r'[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}/w/'  # PeerTube (valid hostname with TLD required)
    r')[^\s]+'
)

def is_safe_url(url: str) -> bool:
    """Early check that a URL is a public http(s) URL: scheme, literal and local-looking hosts, and
    one DNS lookup whose every address must be public (a failed lookup counts as unsafe).

    This is only the first line of defence and gives a clear message to the user. The real guard is
    the connection itself: urllib fetches and yt-dlp go through netsafe, which resolves, validates
    and pins the address of every connection, including redirects and later requests."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        host = parsed.hostname
        if not host:
            return False
        host = host.lower().strip()
        if host in ("metadata.google.internal", "instance-data") or netsafe.static_host_blocked(host, block_example=False):
            return False
        netsafe.resolve_public(host, parsed.port or (443 if parsed.scheme.lower() == "https" else 80))
        return True
    except (netsafe.BlockedAddressError, ValueError):
        return False
    except Exception:
        return False

YANDEX_PREVIEW_RE = re.compile(
    r'https?://(?:www\.)?yandex\.(?:ru|by|kz|com|ua)/video/preview/\d+'
)

def _is_yandex_preview_url(value: str) -> bool:
    """The value itself is a Yandex preview link, not a URL that only contains one."""
    return bool(YANDEX_PREVIEW_RE.match(value))


def _is_video_ref(value: str) -> bool:
    """What a download accepts: an http(s) URL, or a video ID / short link hash."""
    return value.startswith(("http://", "https://")) or bool(PLAIN_ID_RE.fullmatch(value))


def _is_inside(path: str, directory: str) -> bool:
    """Whether path, with links and '..' resolved, is below directory."""
    root = os.path.realpath(directory)
    real = os.path.realpath(path)
    return real != root and os.path.commonpath([root, real]) == root


AUDIO_ONLY_URL_RE = re.compile(
    r'https?://(?:www\.)?(?:soundcloud\.com|music\.yandex\.(?:ru|com|by|kz)|music\.youtube\.com)/'
)

INSTAGRAM_REEL_RE = re.compile(
    r'https?://(?:www\.|m\.)?(?:instagram\.com|instagr\.am)/(?:[^/]+/)?(?:reel|reels)/[A-Za-z0-9_-]+',
    re.IGNORECASE
)

def _is_instagram_reel(url: str) -> bool:
    """Return True if URL points specifically to an Instagram Reel."""
    return bool(INSTAGRAM_REEL_RE.search(url))

def _unescape_json_string(s: str) -> str:
    r"""Safely unescape JSON string values (like \/ and unicode escapes)."""
    try:
        return json.loads(f'"{s}"')
    except Exception:
        return s.replace('\\/', '/').replace('\\"', '"')


def _parse_time_param(url: str) -> tuple[int | None, int | None]:
    """Parse start and end times from URL parameters (e.g. t=51, t=51-70, start=10, end=20)."""
    try:
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(url)
        q_params = parse_qs(parsed.query)
        
        start_time = None
        end_time = None
        
        # 1. Check start and end parameters
        start_val = q_params.get('start')
        end_val = q_params.get('end')
        
        if start_val:
            start_time = _parse_single_time_str(start_val[0])
        if end_val:
            end_time = _parse_single_time_str(end_val[0])
            
        # 2. Check t parameter
        t_val = q_params.get('t')
        if t_val:
            val = t_val[0]
            # Try to split by range separator (- or ,)
            parts = re.split(r'[-–—,]', val)
            if len(parts) >= 2:
                s_parsed = _parse_single_time_str(parts[0])
                e_parsed = _parse_single_time_str(parts[1])
                if s_parsed is not None:
                    start_time = s_parsed
                if e_parsed is not None:
                    end_time = e_parsed
            else:
                s_parsed = _parse_single_time_str(val)
                if s_parsed is not None:
                    start_time = s_parsed
                    
        return start_time, end_time
    except Exception:
        pass
    return None, None


def _parse_single_time_str(val: str) -> int | None:
    """Parse a single time string like '51', '51.5', '51s', '1m20s', '1h2m3s' into seconds."""
    val = val.strip().lower()
    if not val:
        return None
    try:
        return int(round(float(val)))
    except ValueError:
        pass
    if val.endswith('s'):
        try:
            return int(round(float(val[:-1])))
        except ValueError:
            pass
        
    total_seconds = 0
    pattern = re.compile(r'(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?')
    match = pattern.match(val)
    if match and any(match.groups()):
        h, m, s = match.groups()
        if h: total_seconds += int(h) * 3600
        if m: total_seconds += int(m) * 60
        if s: total_seconds += int(s)
        return total_seconds
    return None


def _parse_timestamp_to_seconds(ts: str) -> int:
    """Convert timestamp string (e.g. '4:39', '04:39', '1:02:04') to seconds."""
    parts = [int(p) for p in ts.strip().split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    elif len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return 0


def _extract_chapters_from_description(desc: str, total_duration: int = 0) -> list[dict]:
    """Parse tracklist/chapters from video description text."""
    if not desc:
        return []

    lines = desc.splitlines()
    raw_chapters = []

    for line in lines:
        line_str = line.strip()
        if not line_str:
            continue
        m = re.search(r"(?:\[|\()?(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\]|\))?(?:\([^)]*\))?", line_str)
        if m:
            ts_match = re.search(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})", m.group(0))
            if ts_match:
                ts_str = ts_match.group(0)
                sec = _parse_timestamp_to_seconds(ts_str)
                title = line_str[:m.start()] + line_str[m.end():]
                title = re.sub(r"^\s*(?:\d+[\.\)]|\-|\–|\—|:)\s*", "", title)
                title = title.strip(" -–—:\t\r\n|[]()")
                if title:
                    raw_chapters.append({"start_time": sec, "title": title})

    if len(raw_chapters) < 2:
        matches = list(re.finditer(r"(?:\[|\()?(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\]|\))?(?:\([^)]*\))?", desc))
        if len(matches) >= 2:
            inline_chapters = []
            for i, m in enumerate(matches):
                ts_match = re.search(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})", m.group(0))
                if ts_match:
                    sec = _parse_timestamp_to_seconds(ts_match.group(0))
                    start_pos = m.end()
                    end_pos = matches[i + 1].start() if i + 1 < len(matches) else len(desc)
                    chunk = desc[start_pos:end_pos].strip()
                    title = re.sub(r"^\s*(?:\d+[\.\)]|\-|\–|\—|:)\s*", "", chunk)
                    title = title.strip(" -–—:\t\r\n|[]()")
                    if title:
                        inline_chapters.append({"start_time": sec, "title": title})
            if len(inline_chapters) >= 2:
                raw_chapters = inline_chapters

    if len(raw_chapters) < 2:
        return []

    raw_chapters.sort(key=lambda x: x["start_time"])
    unique_chapters = []
    seen_starts = set()
    for c in raw_chapters:
        if c["start_time"] not in seen_starts:
            seen_starts.add(c["start_time"])
            unique_chapters.append(c)

    if len(unique_chapters) < 2:
        return []

    result = []
    for i, c in enumerate(unique_chapters):
        st = c["start_time"]
        if i + 1 < len(unique_chapters):
            et = unique_chapters[i + 1]["start_time"]
        else:
            et = total_duration if total_duration > st else st + 300
        if et > st:
            result.append({"start_time": st, "end_time": et, "title": c["title"]})

    return result


def _http_fetch(url: str, *, max_bytes: int, total_timeout: float = 20.0, headers: dict | None = None,
                data: bytes | None = None, upstream: str | None = None, strict: bool = True) -> bytes:
    """Fetch a URL that someone else may have chosen: public addresses only (checked per connection
    and per redirect), a byte cap and a total deadline. upstream=None goes direct."""
    return netsafe.fetch(url, max_bytes=max_bytes, total_timeout=total_timeout, headers=headers,
                         data=data, upstream=upstream, strict=strict)


YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"})
COMMENT_PAGE_MAX_BYTES = 4 * 1024 * 1024
COMMENT_API_MAX_BYTES = 2 * 1024 * 1024
COMMENT_LOOKUP_DEADLINE = 40.0  # seconds for the whole lookup (page + up to 6 continuation requests)


def _is_youtube_url(url: str) -> bool:
    """True only when the host is exactly a YouTube host (not a URL that merely contains the text)."""
    try:
        parts = urllib.parse.urlsplit(url)
        return parts.scheme.lower() in ("http", "https") and (parts.hostname or "").lower() in YOUTUBE_HOSTS
    except ValueError:
        return False


_comment_chapters_mem: dict[str, list] = {}
_comment_chapters_lock = threading.Lock()
comment_lookups = 0  # network lookups done (used by the tests and the load measurement)
_comment_lookup_state = threading.local()  # .failed: the last lookup in this thread ended in an error


def _comment_cache_key(video_url: str) -> str:
    return "cc:" + hashlib.md5(video_url.encode()).hexdigest()[:16]


def _comment_chapters_cached(video_url: str):
    """(found, chapters): the stored result of a comment lookup, memory first, then info_cache.
    A stored empty list means "looked, nothing there"."""
    key = _comment_cache_key(video_url)
    with _comment_chapters_lock:
        if key in _comment_chapters_mem:
            return True, _comment_chapters_mem[key]
    try:
        row = database.get_cached_info(key)
    except Exception:
        row = None
    if row and row[0]:
        try:
            chapters = json.loads(row[0])
            if isinstance(chapters, list):
                with _comment_chapters_lock:
                    if len(_comment_chapters_mem) > 500:
                        _comment_chapters_mem.clear()
                    _comment_chapters_mem[key] = chapters
                return True, chapters
        except ValueError:
            pass
    return False, []


def _comment_chapters_store(video_url: str, chapters: list):
    key = _comment_cache_key(video_url)
    with _comment_chapters_lock:
        if len(_comment_chapters_mem) > 500:
            _comment_chapters_mem.clear()
        _comment_chapters_mem[key] = chapters
    try:
        database.set_cached_info(key, json.dumps(chapters), "")
    except Exception as e:
        logger.debug(f"Could not store comment chapters: {e}")


def _extract_chapters_from_comments(video_url_or_id: str, total_duration: int = 0) -> list[dict]:
    """Fetch top/pinned/linked YouTube comments and extract tracklist chapters if present.

    Only exact YouTube hosts are fetched, through the guard and the YouTube proxy, with byte caps and
    one total deadline."""
    if not video_url_or_id:
        return []
    video_url = _make_yt_url(video_url_or_id) if not (video_url_or_id.startswith("http://") or video_url_or_id.startswith("https://")) else video_url_or_id
    if not _is_youtube_url(video_url):
        return []

    global comment_lookups
    comment_lookups += 1
    _comment_lookup_state.failed = False
    upstream = PROXY or ""
    started = time.monotonic()

    def left():
        return max(1.0, COMMENT_LOOKUP_DEADLINE - (time.monotonic() - started))

    try:
        try:
            html = _http_fetch(video_url, max_bytes=COMMENT_PAGE_MAX_BYTES, total_timeout=min(15.0, left()), upstream=upstream, strict=False, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
                "Cookie": "SOCS=CAISEwgDEgk1Njk1NzU0MDQaAmVuIAEaBgiAk67UBg"
            }).decode("utf-8", errors="replace")
        except Exception:
            _comment_lookup_state.failed = True  # the page could not be read: say nothing about the comments
            raise

        api_key_m = re.search(r"\"INNERTUBE_API_KEY\"\s*:\s*\"([^\"]+)\"", html)
        if not api_key_m:
            _comment_lookup_state.failed = True  # a consent or bot-check page, not "no comments"
            return []
        api_key = api_key_m.group(1)
        tokens = re.findall(r"\"token\"\s*:\s*\"([^\"]+)\"", html)

        answered = 0
        for t in tokens[:6]:
            if time.monotonic() - started > COMMENT_LOOKUP_DEADLINE:
                _comment_lookup_state.failed = True
                break
            post_data = {
                "context": {"client": {"clientName": "WEB", "clientVersion": "2.20240101.01.00", "hl": "en", "gl": "US"}},
                "continuation": t
            }
            next_url = f"https://www.youtube.com/youtubei/v1/next?key={urllib.parse.quote(api_key, safe='')}"
            try:
                res = _http_fetch(next_url, max_bytes=COMMENT_API_MAX_BYTES, total_timeout=min(10.0, left()), upstream=upstream, strict=False,
                                  data=json.dumps(post_data).encode("utf-8"),
                                  headers={"Content-Type": "application/json", "Cookie": "SOCS=CAISEwgDEgk1Njk1NzU0MDQaAmVuIAEaBgiAk67UBg"}
                                  ).decode("utf-8", errors="replace")

                answered += 1
                if "00:00" in res or "0:00" in res:
                    comment_texts = []
                    for c_match in re.finditer(r"\"content\":\s*\"([^\"]+)\"", res):
                        c_text = _unescape_json_string(c_match.group(1))
                        if "00:00" in c_text or "0:00" in c_text:
                            comment_texts.append(c_text)

                    for text in comment_texts:
                        chapters = _extract_chapters_from_description(text, total_duration)
                        if chapters and len(chapters) >= 2:
                            logger.info(f"Extracted {len(chapters)} tracklist chapters from YouTube comments for {video_url}")
                            return chapters
            except Exception as e:
                logger.debug(f"Error checking comment token: {e}")
        if tokens and not answered:
            _comment_lookup_state.failed = True  # every request failed: unknown, not "nothing found"
    except Exception as e:
        logger.debug(f"Could not extract chapters from YouTube comments for {video_url}: {e}")

    return []


def _get_video_chapters(info: dict | None, video_url: str = None, lookup_comments: bool = False) -> list[dict]:
    """Extract and normalize list of chapters from yt-dlp info dictionary or YouTube comments.

    The comment lookup is the expensive part (up to 7 requests), so it runs only when the caller
    allows it (the link-info path, once per video) and its result, including "nothing found", is
    stored in info_cache. Everywhere else a stored result is reused and nothing is fetched."""
    if not info:
        return []
    raw_chapters = info.get("chapters")
    total_dur = int(info.get("duration", 0) or 0)

    if raw_chapters and isinstance(raw_chapters, list) and len(raw_chapters) >= 2:
        chapters = []
        for i, c in enumerate(raw_chapters):
            if not isinstance(c, dict):
                continue
            st = int(round(float(c.get("start_time", 0) or 0)))
            raw_et = c.get("end_time")
            if raw_et is not None:
                et = int(round(float(raw_et)))
            elif i + 1 < len(raw_chapters) and isinstance(raw_chapters[i + 1], dict):
                et = int(round(float(raw_chapters[i + 1].get("start_time", 0) or 0)))
            else:
                et = total_dur if total_dur > st else st + 300
            title = str(c.get("title") or f"Track {i + 1}").strip()
            if et > st:
                chapters.append({"start_time": st, "end_time": et, "title": title})
        if len(chapters) >= 2:
            chapters.sort(key=lambda x: x["start_time"])
            return chapters

    desc_chapters = _extract_chapters_from_description(info.get("description", "") or "", total_dur)
    if desc_chapters and len(desc_chapters) >= 2:
        return desc_chapters

    # Tracklist from pinned/top/linked YouTube comments: stored result first, one lookup per video
    target_url = video_url or info.get("webpage_url") or info.get("original_url") or info.get("id")
    if target_url:
        full_url = _make_yt_url(target_url) if not str(target_url).startswith(("http://", "https://")) else target_url
        if _is_youtube_url(full_url):
            found, comment_chapters = _comment_chapters_cached(full_url)
            if not found and lookup_comments:
                _comment_lookup_state.failed = False
                comment_chapters = _extract_chapters_from_comments(full_url, total_dur)
                if not getattr(_comment_lookup_state, "failed", False):  # an error is not "no tracklist": try again next time
                    _comment_chapters_store(full_url, comment_chapters if len(comment_chapters) >= 2 else [])
            if comment_chapters and len(comment_chapters) >= 2:
                info["chapters"] = comment_chapters
                return comment_chapters

    return []


def _find_chapter(chapters: list[dict], start_time: int | None, end_time: int | None) -> tuple[int | None, dict | None]:
    """Find the chapter corresponding to start_time and optional end_time."""
    if not chapters or start_time is None:
        return None, None
    for idx, c in enumerate(chapters):
        st = c.get("start_time", 0)
        et = c.get("end_time", 0)
        if abs(st - start_time) <= 2:
            return idx, c
        if st <= start_time < et:
            return idx, c
    return None, None


# Video chapters longer than this are offered in equal parts: at 360p a section
# costs ~3.8 MB/min, so 10 minutes keeps each part well under MAX_FILESIZE_MB.
VIDEO_PART_MAX_SECONDS = 600


def _split_range(start: int, end: int, max_len: int = VIDEO_PART_MAX_SECONDS) -> list[tuple[int, int]]:
    """Split [start, end) into the fewest equal parts no longer than max_len seconds."""
    total = end - start
    if total <= max_len:
        return [(start, end)]
    n = math.ceil(total / max_len)
    bounds = [start + round(i * total / n) for i in range(n + 1)]
    return list(zip(bounds[:-1], bounds[1:]))


# Audio longer than MAX_DURATION_AUDIO without chapters is offered in parts on
# the same 10-minute grid as video chunks; each part is a stream copy (~10 MB).
AUDIO_PART_SECONDS = 600


def _audio_parts(total_duration: int) -> list[tuple[int, int]]:
    """10-minute parts of an audio too long to send whole, or [] if it fits whole.

    A tail shorter than a minute is merged into the previous part.
    """
    if not total_duration or total_duration <= MAX_DURATION_AUDIO:
        return []
    parts = [(s, min(s + AUDIO_PART_SECONDS, total_duration)) for s in range(0, total_duration, AUDIO_PART_SECONDS)]
    if len(parts) > 1 and parts[-1][1] - parts[-1][0] < 60:
        parts[-2] = (parts[-2][0], parts[-1][1])
        parts.pop()
    return parts


def _find_audio_part(total_duration: int, start_time: int | None, end_time: int | None) -> tuple[int | None, list[tuple[int, int]]]:
    """(index, parts) if [start_time, end_time] is one of the audio parts, else (None, parts)."""
    parts = _audio_parts(total_duration)
    if start_time is None:
        return None, parts
    for i, (s, e) in enumerate(parts):
        if abs(s - start_time) <= 2 and (end_time is None or abs(e - end_time) <= 2):
            return i, parts
    return None, parts


def _audio_part_names(info: dict, part_idx: int, total_parts: int) -> tuple[str, str, str]:
    """(title, album, artist) for one part of a long recording saved to Navidrome."""
    video_title = info.get("orig_title") or info.get("video_title") or info.get("title") or "Unknown"
    artist = info.get("artist") or info.get("uploader") or info.get("channel") or info.get("creator") or "Unknown Artist"
    width = len(str(total_parts))
    title = f"{video_title} (Part {part_idx + 1:0{width}d}/{total_parts})"
    return title, video_title, artist


def _chapter_bounds(chapter: dict) -> tuple[int, int]:
    return int(round(float(chapter["start_time"]))), int(round(float(chapter["end_time"])))


def _find_video_part(parts: list[tuple[int, int]], start_time: int | None, end_time: int | None) -> int | None:
    """Index of the part matching [start_time, end_time] (±2 s, like _find_chapter).

    Both ends must match, so a whole-chapter range from an older link is not
    mistaken for its first part.
    """
    if start_time is None or len(parts) < 2:
        return None
    for i, (s, e) in enumerate(parts):
        if abs(s - start_time) <= 2 and (end_time is None or abs(e - end_time) <= 2):
            return i
    return None


def _next_video_section(chapters: list[dict], ch_idx: int, start_time: int | None, end_time: int | None) -> tuple[str, str, int, int] | None:
    """Label and range of the video section to offer after [start_time, end_time].

    Next part of the same chapter if it is split, otherwise the first part of the
    next chapter. Returns (kind, label, start, end), kind being "part" or "track",
    or None after the last chapter.
    """
    parts = _split_range(*_chapter_bounds(chapters[ch_idx]))
    part_idx = _find_video_part(parts, start_time, end_time)
    if part_idx is not None and part_idx + 1 < len(parts):
        s, e = parts[part_idx + 1]
        return "part", f"{chapters[ch_idx]['title']}, part {part_idx + 2}/{len(parts)}", s, e
    if ch_idx + 1 < len(chapters):
        next_ch = chapters[ch_idx + 1]
        next_parts = _split_range(*_chapter_bounds(next_ch))
        s, e = next_parts[0]
        label = next_ch["title"] if len(next_parts) == 1 else f"{next_ch['title']}, part 1/{len(next_parts)}"
        return "track", label, s, e
    return None



YANDEX_PREVIEW_MAX_LOOKUPS = 5


def _resolve_yandex_preview(yandex_url: str) -> str | None:
    """Resolve Yandex video preview URL to the original video URL."""
    t_param = None
    try:
        from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
        parsed_orig = urlparse(yandex_url)
        q_params = parse_qs(parsed_orig.query)
        if 't' in q_params:
            t_param = q_params['t'][0]
    except Exception:
        pass

    try:
        html = _http_fetch(
            yandex_url, max_bytes=3 * 1024 * 1024, total_timeout=20.0, strict=False,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
            }
        ).decode('utf-8', errors='replace')

        candidates = []
        # 1. "videoUrl"
        for m in re.findall(r'"videoUrl"\s*:\s*"([^"]+)"', html):
            candidates.append(_unescape_json_string(m))
        # 2. "embedUrl"
        for m in re.findall(r'"embedUrl"\s*:\s*"([^"]+)"', html):
            candidates.append(_unescape_json_string(m))
        # 3. "host" -> "href"
        for m in re.findall(r'"host"\s*:\s*\{[^}]*"href"\s*:\s*"([^"]+)"', html):
            candidates.append(_unescape_json_string(m))

        lookups = 0
        for candidate in dict.fromkeys(c.strip() for c in candidates):
            # The page is not trusted: only a public http(s) URL of a supported site is taken
            if not candidate.startswith(("http://", "https://")):
                continue
            if YT_URL_RE.search(candidate) or SUPPORTED_URL_RE.search(candidate):
                if lookups >= YANDEX_PREVIEW_MAX_LOOKUPS:  # is_safe_url does a DNS lookup
                    break
                lookups += 1
                if not is_safe_url(candidate):
                    continue
                # Append timestamp parameter if it was in the original Yandex URL
                if t_param:
                    try:
                        parsed_cand = urlparse(candidate)
                        cand_query = parse_qs(parsed_cand.query)
                        if 't' not in cand_query:
                            cand_query['t'] = [t_param]
                            new_query = urlencode(cand_query, doseq=True)
                            candidate = urlunparse(parsed_cand._replace(query=new_query))
                    except Exception:
                        pass
                logger.info(f"Resolved Yandex preview {yandex_url} to: {candidate}")
                return candidate
    except Exception as e:
        logger.error(f"Error resolving Yandex preview URL {yandex_url}: {e}")
    return None


def _parse_yandex_music_url(url: str) -> tuple[str, str | None] | None:
    """Extract track_id and album_id from Yandex Music URL."""
    m = re.search(r'/album/(\d+)/track/(\d+)', url)
    if m:
        return m.group(2), m.group(1)
    m = re.search(r'/track/(\d+)', url)
    if m:
        return m.group(1), None
    return None


def _yandex_proxy() -> str | None:
    return os.getenv("YANDEX_PROXY") or os.getenv("RU_PROXY") or os.getenv("PROXY") or None


def _yandex_client(token: str):
    """Yandex Music client whose own requests use the Yandex proxy. The proxy is handed to this client
    object only: the process environment is never touched, so concurrent calls cannot leak it into
    other requests (audit finding M8)."""
    from yandex_music import Client
    proxy = _yandex_proxy()
    if not proxy:
        return Client(token).init()
    from yandex_music.utils.request import Request
    return Client(token, request=Request(proxy_url=proxy)).init()


def _fetch_yandex_metadata(track_id: str, token: str) -> dict:
    """Fetch track metadata from Yandex Music API using OAuth token."""
    client = _yandex_client(token)
    tracks = client.tracks(track_id)
    if not tracks:
        raise ValueError("Track not found on Yandex Music.")
    track = tracks[0]

    artists = [a.name for a in track.artists if a.name]
    artist_str = ", ".join(artists) if artists else "Unknown Artist"

    albums = [al.title for al in track.albums if al.title]
    album_str = albums[0] if albums else "Singles"

    year = None
    if track.albums and getattr(track.albums[0], 'year', None):
        year = str(track.albums[0].year)

    cover_url = None
    if track.cover_uri:
        cover_url = "https://" + track.cover_uri.replace("%%", "400x400")

    lyrics_text = None
    try:
        supplement = track.get_supplement()
        if supplement and supplement.lyrics:
            lyrics_text = supplement.lyrics.full_lyrics
    except Exception:
        pass

    return {
        "id": track_id,
        "title": track.title,
        "duration": track.duration_ms / 1000.0 if track.duration_ms else 0.0,
        "thumbnail": cover_url,
        "artist": artist_str,
        "uploader": artist_str,
        "album": album_str,
        "year": year,
        "lyrics": lyrics_text,
        "ext": "mp3",
        "extractor": "yandexmusic",
    }


def _download_yandex_track(track_id: str, token: str, filepath: str):
    """Download Yandex Music track using OAuth token."""
    client = _yandex_client(token)
    tracks = client.tracks(track_id)
    if not tracks:
        raise ValueError("Track not found on Yandex Music.")
    track = tracks[0]
    track.download(filepath)


def _make_yt_url(video_id: str) -> str:
    if video_id.startswith("http://") or video_id.startswith("https://"):
        if _active_yandex_tld and _is_yandex_music_url(video_id):
            video_id = re.sub(r'(https?://music\.yandex\.)(?:ru|com|by|kz|uz)(/)', f'\\g<1>{_active_yandex_tld}\\2', video_id)
        return video_id
    return f"https://youtu.be/{video_id}"


def _extract_video_id(text: str) -> str | None:
    """Extract YouTube video ID or recognize supported full URLs / short hashes.
    
    This function handles both raw IDs/URLs and full command strings 
    (e.g. '/yt_ID', '/yt_ID_0_600', or '/yt URL') by using non-anchored searches.
    """
    text = text.strip()
    
    # 0. Check underscore range suffix: e.g. ID_START_END (3RBNboYUlVI_600_1200 or 3RBNboYUlVI_0_600)
    m_range = re.search(r'(?:^|[_ ])([a-zA-Z0-9_-]{11,16})_(\d+)_(\d+)$', text)
    if m_range:
        base_id = m_range.group(1)
        start_sec = m_range.group(2)
        end_sec = m_range.group(3)
        resolved_base = database.resolve_url(base_id) if len(base_id) == 16 else None
        if resolved_base:
            sep = "&" if "?" in resolved_base else "?"
            return f"{resolved_base}{sep}start={start_sec}&end={end_sec}"
        return f"https://youtu.be/{base_id}?start={start_sec}&end={end_sec}"

    # Check query params attached to raw ID
    if ('?' in text or '&' in text) and not text.startswith("http://") and not text.startswith("https://"):
        parts = text.split('?', 1)
        base_id = parts[0].strip()
        query_part = '?' + parts[1] if len(parts) > 1 else ''
        m_base = re.search(r'(?:^|[_ ])([a-zA-Z0-9_-]{11,16})$', base_id)
        if m_base:
            target_id = m_base.group(1)
            resolved_base = database.resolve_url(target_id) if len(target_id) == 16 else None
            if resolved_base:
                sep = "&" if "?" in resolved_base else "?"
                return f"{resolved_base}{sep}{parts[1]}"
            return f"https://youtu.be/{target_id}{query_part}"

    # 1. Check if it's a short hash for a full URL (stored in database)
    m_hash = re.search(r'(?:^|[_ ])([a-f0-9]{16})$', text)
    if m_hash:
        resolved = database.resolve_url(m_hash.group(1))
        if resolved:
            return resolved
        
    # 2. Supported non-YouTube URLs: Return the FULL URL
    m_supported = SUPPORTED_URL_RE.search(text)
    if m_supported:
        return m_supported.group(0)
        
    # 3. YouTube URL -> 11-char ID (unless it has a time parameter)
    m_yt = YT_URL_RE.search(text)
    if m_yt:
        if 't=' in text or 'start=' in text or 'end=' in text or 'lc=' in text:
            m_any_url = re.search(r'https?://[^\s]+', text)
            if m_any_url:
                return m_any_url.group(0)
        return m_yt.group(1)
        
    # 4. Direct YouTube 11-char ID or generic 11-16 char ID
    m_id = re.search(r'(?:^|[_ ])([a-zA-Z0-9_-]{11,16})$', text)
    if m_id:
        if len(m_id.group(1)) == 16:
            resolved = database.resolve_url(m_id.group(1))
            if resolved:
                return resolved
        return m_id.group(1)
        
    # 5. Fallback: if there's an http link anywhere, return it
    if "http://" in text or "https://" in text:
        m_any_url = re.search(r'https?://[^\s]+', text)
        if m_any_url:
            return m_any_url.group(0)

    return None


def _format_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "?"
    try:
        sec = int(round(float(seconds)))
    except (ValueError, TypeError):
        return "?"
    if sec < 0:
        return "?"
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _format_time_range(start_sec: int | float | None, end_sec: int | float | None) -> str:
    return f"{_format_duration(start_sec)}-{_format_duration(end_sec)}"


def _time_range_error(start_time: int | None, end_time: int | None) -> str | None:
    """Why a requested range cannot be cut, or None. 0 is a value, not "not given"."""
    if (start_time is not None and start_time < 0) or (end_time is not None and end_time < 0):
        return "Time values cannot be negative"
    if end_time is not None and end_time <= (start_time or 0):
        return "End time must be after start time"
    return None


def _get_base_video_id(video_id: str) -> str:
    """Extract clean video ID or short hash without query string or time range parameters."""
    m_yt = YT_URL_RE.search(video_id)
    if m_yt:
        return m_yt.group(1)
    if video_id.startswith(("http://", "https://")):
        # other sites may name the video in the query (watch?v=...): drop only the time range
        # no fragment: a later "?start=...&end=..." is appended to the end and must stay a query
        base = video_id.partition("#")[0]
        if "?" not in base:
            return base
        parts = urllib.parse.urlsplit(base)
        query = "&".join(p for p in parts.query.split("&") if p.partition("=")[0] not in ("t", "start", "end"))
        return urllib.parse.urlunsplit(parts._replace(query=query))
    base = video_id.split('?')[0].split('&')[0]
    m_range = re.match(r'^([a-zA-Z0-9_-]{11,16})_\d+_\d+$', base)
    if m_range:
        return m_range.group(1)
    return base



def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.0f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


# ── Admin helpers (from deltachat_ntfy pattern) ──

def admin_key_contact_id(bot, accid):
    """The admin's contact WITH their key, for messages to the admin.

    The core keeps an address-only contact and one contact per key for each address, and
    lookup_contact_id_by_addr / create_contact give the address-only one: current cores cannot
    send to it ("e2e encryption unavailable"), so admin notices were lost. The key contact with
    the fingerprint saved by /initadmin is preferred, then the most recently seen key contact of
    the admin address (another device of the admin), then the old lookup (older cores)."""
    email = (database.get_config("admin_dc_email") or "").strip().lower()
    if not email:
        return None
    admin_fp = re.sub(r"[^0-9A-F]", "", (database.get_admin_fingerprint() or "").upper())
    try:
        candidates = bot.rpc.get_contact_ids(accid, 0, email) or []
    except Exception as e:
        logger.debug(f"Could not list admin contacts: {e}")
        candidates = []
    key_contacts = []
    for cid in candidates:
        try:
            c = bot.rpc.get_contact(accid, cid)
            get_val = c.get if isinstance(c, dict) else (lambda k, d=None, _c=c: getattr(_c, k, d))
            # core 2.71 dropped `is_key_contact` (every listed contact is a key contact): absent means yes
            if (get_val("address") or "").strip().lower() != email or not get_val("is_key_contact", True):
                continue
            if admin_fp and admin_fp in (_get_contact_fingerprint(bot, accid, cid, c) or "").split(","):
                return cid
            key_contacts.append((get_val("last_seen", 0) or 0, cid))
        except Exception:
            continue
    if key_contacts:
        return max(key_contacts)[1]
    try:
        return bot.rpc.lookup_contact_id_by_addr(accid, email) or None
    except Exception:
        return None


def _get_contact_fingerprint(bot, accid, contact_id, contact=None):
    """The contact's key fingerprint, or None; see dc_fingerprint. `contact` is unused, kept for callers."""
    return dc_fingerprint.get_contact_fingerprint(bot.rpc, accid, contact_id)


_admin_without_fp_warned = False


def _is_dc_admin(bot, accid, contact_id):
    """Check if the given contact is the bot administrator: by the stored key fingerprint only.

    An address is not an identity (a mail with a forged From passes for an address-only contact), so
    without a stored fingerprint nobody is admin (finding M7). Set it with /initadmin or
    `set_admin.py --fingerprint`."""
    global _admin_without_fp_warned
    try:
        contact = None
        try:
            contact = bot.rpc.get_contact(accid, contact_id)
        except Exception:
            pass
        
        if not contact:
            return False

        # Safety check: bot itself is never the admin
        if contact_id == 1:
            return False

        # 1. Check fingerprint (strongest)
        admin_fp = database.get_admin_fingerprint()
        if admin_fp:
            c_fp = _get_contact_fingerprint(bot, accid, contact_id, contact=contact)
            if c_fp:
                # c_fp might be a comma-separated list if multiple keys were found
                if admin_fp.upper() in c_fp.upper().split(','):
                    return True
            
            # If fingerprint is set but didn't match (or couldn't be retrieved), 
            # we REJECT even if email matches (security hardening)
            logger.debug(f"Admin check: Fingerprint mismatch or missing for {contact_id}")
            return False
        
        if not _admin_without_fp_warned and database.get_config("admin_dc_email"):
            _admin_without_fp_warned = True
            logger.warning("An admin address is stored but no admin fingerprint: nobody is admin until a "
                           "fingerprint is set (python3 set_admin.py --fingerprint <40 hex>).")

    except Exception as e:
        logger.error(f"Critical error in admin check: {e}")
    return False


def _is_rate_limited(bot, accid, from_id) -> bool:
    """Returns True if user is rate limited. Admin is exempt."""
    if _is_dc_admin(bot, accid, from_id):
        return False
    now = time.time()
    with _user_rate_limits_lock:
        last = _user_rate_limits.get(from_id, 0)
        if now - last < RATE_LIMIT_SECONDS:
            return True
        _user_rate_limits[from_id] = now
        if len(_user_rate_limits) > 500:
            cutoff = now - max(60.0, RATE_LIMIT_SECONDS * 2)
            expired = [uid for uid, t in _user_rate_limits.items() if t < cutoff]
            for uid in expired:
                del _user_rate_limits[uid]
        return False


def _send(bot, accid, chat_id, text, file=None, quoted_message_id=None):
    """Send a message and track transport stats."""
    msg_data = MsgData(text=text)
    if file:
        msg_data.file = file
    if quoted_message_id:
        msg_data.quoted_message_id = quoted_message_id
        
    try:
        msg_id = bot.rpc.send_msg(accid, chat_id, msg_data)
        
        return msg_id
    except Exception as e:
        logger.error(f"Failed to send message to chat {chat_id}: {e}")
        return None


def _react(bot, accid, msg_id, emoji: str):
    """Set a reaction on a message."""
    try:
        # emoji_list expects a list of strings
        bot.rpc.send_reaction(accid, msg_id, [emoji] if emoji else [])
    except Exception as e:
        logger.debug(f"Failed to set reaction on msg {msg_id}: {e}")


def _get_cache_id(video_id: str) -> str:
    """Name of a video's cache, thumbnail and output files: an ID as it is, anything else hashed."""
    if PLAIN_ID_RE.fullmatch(video_id):
        return video_id
    return hashlib.md5(video_id.encode()).hexdigest()[:16]

def _find_cached_file(video_id: str, download_type: str) -> str | None:
    """Find the cached file path if it exists, checking for different extensions and non-empty size."""
    cache_id = _get_cache_id(video_id)
    if download_type == "video":
        path = os.path.join(CACHE_DIR, f"{cache_id}.mp4")
        if os.path.exists(path):
            if os.path.getsize(path) > 0:
                return path
            else:
                try:
                    os.remove(path)
                except OSError:
                    pass
    else:
        for ext in [".opus", ".m4a", ".mp3", ".ogg"]:
            path = os.path.join(CACHE_DIR, f"{cache_id}{ext}")
            if os.path.exists(path):
                if os.path.getsize(path) > 0:
                    return path
                else:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
    return None


# ── yt-dlp wrappers ──

def _find_file_in_dir(directory: str, extensions: list[str] = None, prefix: str = None) -> str | None:
    """Find a file in directory matching extensions and/or prefix. Returns the largest match."""
    if not os.path.isdir(directory):
        return None
    candidates = []
    for f in os.listdir(directory):
        fpath = os.path.join(directory, f)
        if not os.path.isfile(fpath) or os.path.getsize(fpath) == 0:
            continue
        
        # Exclude known incomplete download extensions
        if f.lower().endswith('.part') or f.lower().endswith('.ytdl') or f.lower().endswith('.temp'):
            continue
            
        match_ext = not extensions or any(f.lower().endswith(ext.lower()) for ext in extensions)
        match_prefix = not prefix or f.lower().startswith(prefix.lower())
        
        if match_ext and match_prefix:
            candidates.append(fpath)
    
    if not candidates and prefix:
        # Fallback: ignore extensions if we have a prefix and no match found
        for f in os.listdir(directory):
            fpath = os.path.join(directory, f)
            if os.path.isfile(fpath):
                # Exclude known incomplete download extensions
                if f.lower().endswith('.part') or f.lower().endswith('.ytdl') or f.lower().endswith('.temp'):
                    continue
                if f.lower().startswith(prefix.lower()):
                    candidates.append(fpath)
                
    if not candidates:
        return None
        
    # Return the largest file (to avoid picking up small .temp or .ytdl files)
    return max(candidates, key=os.path.getsize)


def _is_bot_blocked(bot, accid, msg) -> bool:
    """Return True if the message is from a bot and that bot is NOT whitelisted in ALLOWED_BOT_EMAILS."""
    if not getattr(msg, 'is_bot', False):
        return False
        
    allowed_bots_env = os.environ.get("ALLOWED_BOT_EMAILS", "")
    allowed_bots = [e.strip().lower() for e in allowed_bots_env.split(",") if e.strip()]
    
    try:
        contact = bot.rpc.get_contact(accid, msg.from_id)
        sender_email = contact.address.lower().strip() if contact and contact.address else ""
    except Exception:
        sender_email = ""
        
    if sender_email and sender_email in allowed_bots:
        return False  # Allowed
        
    return True  # Blocked

# deno runs yt-dlp's JavaScript challenges; the Dockerfile installs it into /usr/local/bin
DENO_PATH = os.getenv("DENO_PATH") or shutil.which("deno") or "/usr/local/bin/deno"

# Proxy settings
PROXY = os.getenv("PROXY")
YANDEX_PROXY = os.getenv("YANDEX_PROXY")
RU_PROXY = os.getenv("RU_PROXY")
BACKUP_PROXY = os.getenv("BACKUP_PROXY")

RU_SERVICE_DOMAINS = (
    "vk.com",
    "vkvideo.ru",
    "vk.ru",
    "rutube.ru",
    "ya.ru",
    "dzen.ru",
    "ok.ru",
    "odnoklassniki.ru",
    "mail.ru",
    "smotrim.ru",
    "1tv.ru",
    "ntv.ru",
)

_YANDEX_HOST_RE = re.compile(
    r'(?:^|\.)(?:yandex\.(?:ru|by|kz|uz|ua|com|com\.tr|net|az|am|ge|kg|md|tj|tm)|ya\.ru)$')


def _url_host(url: str) -> str:
    """Host of an http(s) URL, lower case; "" for anything else."""
    try:
        parts = urllib.parse.urlsplit(url or "")
        if parts.scheme.lower() not in ("http", "https"):
            return ""
        return (parts.hostname or "").rstrip(".")
    except ValueError:
        return ""


def _is_yandex_url(url: str) -> bool:
    return bool(_YANDEX_HOST_RE.search(_url_host(url)))


_YANDEX_MUSIC_HOST_RE = re.compile(r'^(?:www\.)?music\.yandex\.(?:ru|by|kz|uz|com)$')


def _is_yandex_music_url(url: str) -> bool:
    """A Yandex Music link by its host, not one that only mentions it."""
    return bool(_YANDEX_MUSIC_HOST_RE.match(_url_host(url)))


def _is_ru_service_url(url: str) -> bool:
    """Detect if a URL belongs to a Russian video/music streaming service (by its host only)."""
    host = _url_host(url)
    if not host:
        return False
    return _is_yandex_url(url) or any(host == d or host.endswith("." + d) for d in RU_SERVICE_DOMAINS)

def _get_active_proxy(url: str = None, custom_proxy: str = None) -> str | None:
    """Determine the active proxy to use for a given URL based on service and overrides."""
    if custom_proxy is not None:
        return custom_proxy if custom_proxy != "" else None
    if not url:
        return PROXY
    url_str = _make_yt_url(url)
    if _is_yandex_url(url_str):
        return YANDEX_PROXY or RU_PROXY or PROXY
    if _is_ru_service_url(url_str):
        return RU_PROXY or PROXY
    return PROXY

def _channel_proxy(channel: str | None, page_url: str) -> str:
    """Upstream ("" = direct) for a picture that belongs to page_url, which `channel` (a name as in
    DOWNLOAD_CONFIG_ORDER) reached. Direct only when the page itself was fetched direct: a failed
    fetch through a proxy is never repeated without it."""
    source = (channel or "default").partition("+")[0]
    if source == "direct":
        return ""
    if source == "ru" and RU_PROXY:
        return RU_PROXY
    if source == "backup" and BACKUP_PROXY:
        return BACKUP_PROXY
    return _get_active_proxy(page_url) or ""


_active_yandex_tld = None

def _clean_error(err: str) -> str:
    """Clean up raw yt-dlp error messages to be user-friendly."""
    if not err:
        return "Unknown error"
    err_lower = err.lower()
    if "there is no video in this post" in err_lower or "no video in this post" in err_lower:
        return "Instagram error: There is no video in this post."
    if "no video could be found in this tweet" in err_lower:  # x.com / twitter.com post without a video
        return "There is no video in this post."
    if "the page needs to be reloaded" in err_lower:
        return "YouTube error: The page needs to be reloaded (cookies in data/cookies.txt may be expired, invalid, or flagged by YouTube bot protection)."
    if "unable to download video data: http error 403: forbidden" in err_lower or "http error 403: forbidden" in err_lower:
        return "YouTube error: HTTP Error 403: Forbidden (access blocked by YouTube bot protection/IP restriction)."
    if "argument of type 'bool'" in err_lower:
        return "Yandex Music error: Content is unavailable (might be restricted to Russia/CIS, require a subscription, or Yandex is captcha-blocking the request)."
    if "uploader has not made this video available in your country" in err_lower:
        m = re.search(r'(This video is available in[^\n\r]+)', err, re.IGNORECASE)
        if m:
            info = m.group(1).strip()
            return f"This video is not available in the bot's country/region ({info})"
        return "This video is not available in the bot's country/region."
    return err


def _clean_ffmpeg_error(stderr_bytes_or_str: bytes | str) -> str:
    """Extract the meaningful error message from ffmpeg stderr output, ignoring header banners."""
    if isinstance(stderr_bytes_or_str, bytes):
        text = stderr_bytes_or_str.decode('utf-8', errors='replace')
    else:
        text = str(stderr_bytes_or_str or '')
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    meaningful = [
        line for line in lines
        if not line.startswith("ffmpeg version")
        and not line.startswith("built with")
        and not line.startswith("configuration:")
        and not line.startswith("libav")
        and not line.startswith("libsw")
        and not line.startswith("Input #")
        and not line.startswith("Output #")
        and not line.startswith("Stream mapping:")
        and not line.startswith("Press [q]")
        and not line.startswith("size=")
        and not line.startswith("frame=")
        and not line.startswith("[out#")
    ]
    if meaningful:
        return " | ".join(meaningful[-2:])
    return text[-120:].strip() if text else "Unknown ffmpeg error"

# ── Subprocess, cookie and error helpers ──

COOKIES_PATH = os.path.join("data", "cookies.txt")
# The ffmpeg that yt-dlp starts: a wrapper that refuses non-http network inputs (see ytguard/ffmpeg).
# Present in the container image (the Dockerfile links ffprobe next to it); not used on a dev machine.
FFMPEG_GUARD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ytguard")
_cookie_lock = threading.Lock()
_cookie_sig: dict[str, tuple[int, int]] = {}  # path -> (mtime_ns, size) of the file as we last left it


class SlotBusy(Exception):
    """No yt-dlp / ffmpeg slot became free in time."""


class DirTooLarge(Exception):
    """The watched directory grew over its cap and the process group was killed."""


class OutputTooLarge(DirTooLarge):
    """The command printed more than TOOL_MAX_STDOUT_BYTES and the process group was killed."""


class DownloadStalled(Exception):
    """The watched directory stopped growing for too long mid-download and the process group was killed."""


@contextlib.asynccontextmanager
async def _slot(sem: threading.BoundedSemaphore, wait: float | None):
    """Take a slot of a threading semaphore. The blocking wait is fine here: every download or
    link-info thread runs exactly one coroutine on its own event loop. A threading semaphore works
    across those loops, unlike asyncio.Semaphore (finding H1)."""
    if not sem.acquire(True, wait):
        raise SlotBusy()
    try:
        yield
    finally:
        sem.release()


def _kill_group(proc) -> None:
    """SIGKILL the whole process group of a child started with start_new_session=True (yt-dlp with
    its ffmpeg and deno children), not just the parent."""
    pid = getattr(proc, "pid", None)
    # Only ever a real child's own group: never pid 0 or 1, never our own process or group (a stand-in
    # process object in a test, or a bug, must not be able to signal the bot itself or the host's init).
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or pid in (os.getpid(), os.getpgrp()):
        return
    try:
        os.killpg(pid, signal.SIGKILL)
        with _proc_stats_lock:
            _proc_stats["killed_groups"] += 1
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _dir_size(path: str) -> int:
    total = 0
    stack = [path]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
             "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "TZ")


# PO tokens (POT_PROVIDER=1): yt-dlp's bgutil plugin runs the BotGuard script (Deno, installed in the image) to get
# the tokens YouTube asks for from addresses it distrusts. The script runs as a child of yt-dlp, so it has the same
# filtered environment and gets the same local filtering proxy as its upstream (-p): its requests never go around it.
BGUTIL_SERVER_HOME = "/opt/bgutil/server"


def _pot_enabled() -> bool:
    return (os.getenv("POT_PROVIDER") or "").strip().lower() in ("1", "true", "yes", "on")


def _pot_args() -> list[str]:
    """yt-dlp arguments that switch the PO token provider on (empty when POT_PROVIDER is off, so the plugin
    finds no script and does nothing). The same for every channel: direct, PROXY, RU_PROXY, backup."""
    if not _pot_enabled():
        return []
    return ["--extractor-args", f"youtubepot-bgutilscript:server_home={BGUTIL_SERVER_HOME}"]


def _proxy_download_args(url: str, active_proxy: str | None) -> list[str]:
    """Network settings for a download through a proxy channel: shorter read timeout, fewer retries, and
    smaller Range requests for YouTube media, so a dead route fails in about a minute instead of 2.5 and a
    stalled chunk is re-requested instead of the whole stream hanging. Empty for the direct channel
    (yt-dlp's defaults stay there: nothing else to fall back to is implied)."""
    if not active_proxy:
        return []
    args = ["--socket-timeout", str(PROXY_SOCKET_TIMEOUT), "--retries", str(PROXY_RETRIES),
            "--fragment-retries", str(PROXY_RETRIES), "--retry-sleep", "http:1"]
    if _is_youtube_url(_make_yt_url(url)):
        args += ["--http-chunk-size", PROXY_CHUNK_SIZE]
    return args


# ── Per-channel download settings (1.19.2) ──
# Three switches, each set per channel by the names of DOWNLOAD_CONFIG_ORDER (a name without "+cookies" and the
# same name with it are two channels). Found by the ru stream-drop study of 2026-12-21: the ru route stalls on the
# first media request of "cold" videos (a full retry on the same channel passed 5 of 5), its manifest.googlevideo.com
# handshake hangs for about 10 s on every run, and ffmpeg sections through it never worked (0 of 12).
#   DOWNLOAD_STREAM_RETRY=ru:1,ru+cookies:1   one full repeat of a download on the same channel after a stream error
#   DOWNLOAD_SKIP_HLS=ru,ru+cookies           yt-dlp --extractor-args youtube:skip=hls
#   DOWNLOAD_SECTION_LOCAL=ru,ru+cookies     a video section is the normal download cut locally, not ffmpeg's --download-sections
# Unset or empty: the defaults below (ru on, every other channel off). "none": off everywhere. Nothing secret is read.
DEFAULT_STREAM_RETRY = {"ru": 1, "ru+cookies": 1}
DEFAULT_SKIP_HLS = frozenset({"ru", "ru+cookies"})
DEFAULT_SECTION_LOCAL = frozenset({"ru", "ru+cookies"})
MAX_STREAM_RETRY = 2
_warned_channel_settings: set[str] = set()


def _channel_setting_items(var: str):
    """[(name, value-or-None)] of a DOWNLOAD_* list, or None when the variable is unset or empty (= defaults).
    Unknown names and bad values are ignored with one warning each."""
    raw = (os.getenv(var) or "").strip().lower()
    if not raw:
        return None
    items = []
    for part in raw.split(","):
        part = part.strip().replace(" ", "")
        if not part or part == "none":
            continue
        name, sep, value = part.partition(":")
        if name not in _CONFIG_NAMES:
            if f"{var}:{name}" not in _warned_channel_settings:
                _warned_channel_settings.add(f"{var}:{name}")
                logger.warning(f"{var}: ignoring unknown channel {name!r} (known: {', '.join(_CONFIG_NAMES)})")
            continue
        items.append((name, value if sep else None))
    return items


def _channel_flag(var: str, default: frozenset, channel: str) -> bool:
    items = _channel_setting_items(var)
    if items is None:
        return channel in default
    return any(n == channel for n, _ in items)


def _stream_retries(channel: str) -> int:
    """Full repeats of a download on this channel after a stream error (0..MAX_STREAM_RETRY)."""
    items = _channel_setting_items("DOWNLOAD_STREAM_RETRY")
    if items is None:
        return DEFAULT_STREAM_RETRY.get(channel, 0)
    for name, value in items:
        if name != channel:
            continue
        try:
            return max(0, min(MAX_STREAM_RETRY, int(value if value is not None else 1)))
        except ValueError:
            if f"DOWNLOAD_STREAM_RETRY:{name}={value}" not in _warned_channel_settings:
                _warned_channel_settings.add(f"DOWNLOAD_STREAM_RETRY:{name}={value}")
                logger.warning(f"DOWNLOAD_STREAM_RETRY: {name}:{value} is not a number; using 0")
            return 0
    return 0


def _skip_hls(channel: str) -> bool:
    return _channel_flag("DOWNLOAD_SKIP_HLS", DEFAULT_SKIP_HLS, channel)


def _section_local(channel: str) -> bool:
    return _channel_flag("DOWNLOAD_SECTION_LOCAL", DEFAULT_SECTION_LOCAL, channel)


def _current_channel(active_proxy, use_cookies: bool) -> str:
    return _stat_channel.get() or _channel_of(active_proxy, use_cookies)


def _youtube_extractor_args(video_id: str, player_client: str | None, custom_proxy, use_cookies: bool) -> list[str]:
    """`--extractor-args youtube:...` for a run: the player client of a retry and/or skip=hls (channels that have
    it on, YouTube links only). Empty when neither applies."""
    parts = []
    if player_client:
        parts.append(f"player_client={player_client}")
    url = _make_yt_url(video_id)
    if _is_youtube_url(url) and _skip_hls(_current_channel(_get_active_proxy(url, custom_proxy), use_cookies)):
        parts.append("skip=hls")
    return ["--extractor-args", "youtube:" + ";".join(parts)] if parts else []


# A failed read of the media stream (not of the page, not a verdict about the video): the first request to
# googlevideo hangs or is cut, yt-dlp gives up after its retries.
_STREAM_ERROR_MARKS = ("read timed out", "got error", "giving up", "more expected", "incompleteread",
                       "connection reset", "connection aborted", "remote end closed", "download stalled")


def _is_stream_error(err_text: str) -> bool:
    low = (err_text or "").lower()
    if _is_video_error(low) or "403" in low or "forbidden" in low:
        return False
    if _error_class(low) in ("signin", "ratelimit", "geo", "size", "busy"):
        return False
    return any(m in low for m in _STREAM_ERROR_MARKS)


def _tool_env(proxy_url: str | None = None) -> dict:
    """Environment for yt-dlp and ffmpeg: no bot secrets (tokens, passwords), and every proxy variable
    pointing at the local filtering proxy so that child tools cannot go around it."""
    env = {k: v for k, v in os.environ.items() if k in _ENV_KEEP or k.startswith("DENO_")}
    if proxy_url:
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[k] = proxy_url
        env["NO_PROXY"] = env["no_proxy"] = ""
    return env


async def _communicate_capped(proc) -> tuple[bytes, bytes]:
    """proc.communicate() with bounded memory: too much stdout kills the group, stderr keeps its end."""
    async def read_stdout():
        chunks, size = [], 0
        while chunk := await proc.stdout.read(65536):
            size += len(chunk)
            if size > TOOL_MAX_STDOUT_BYTES:
                chunks.clear()
                _kill_group(proc)
                while await proc.stdout.read(65536):
                    pass
                raise OutputTooLarge()
            chunks.append(chunk)
        return b"".join(chunks)

    async def read_stderr():
        tail = bytearray()
        while chunk := await proc.stderr.read(65536):
            tail += chunk
            if len(tail) > TOOL_MAX_STDERR_BYTES:
                del tail[:-TOOL_MAX_STDERR_BYTES]
        return bytes(tail)

    tasks = [asyncio.ensure_future(read_stdout()), asyncio.ensure_future(read_stderr())]
    try:
        stdout, stderr = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
    await proc.wait()
    return stdout, stderr


async def _run_tool(cmd: list[str], timeout: float, *, env: dict | None = None,
                    watch_dir: str | None = None, max_dir_bytes: int | None = None,
                    stall_seconds: float | None = None):
    """Run a command in its own process group. Returns (returncode, stdout, stderr).

    On timeout (or cancellation) the whole group is killed, so ffmpeg and deno children do not
    outlive their yt-dlp (finding M3); the group is also swept after a normal exit. With watch_dir
    the directory size is checked every WATCH_INTERVAL seconds and the group is killed above
    max_dir_bytes, which caps downloads whose size the server never announces (finding M2).
    With stall_seconds the group is also killed when the directory has not changed for that long after it
    first grew (the time before the first byte is yt-dlp's own extraction and has its own timeouts).
    Raises asyncio.TimeoutError, DirTooLarge (OutputTooLarge for too much stdout) or DownloadStalled."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True, env=env,
    )
    state = {"oversize": False, "stalled": False}
    watcher = None
    if watch_dir and (max_dir_bytes or stall_seconds):
        baseline = _dir_size(watch_dir)  # files left by an earlier attempt in the same directory do not count

        async def _watch():
            last_size, last_change = baseline, time.monotonic()
            while True:
                await asyncio.sleep(WATCH_INTERVAL)
                size = _dir_size(watch_dir)
                if max_dir_bytes and size - baseline > max_dir_bytes:
                    state["oversize"] = True
                    _kill_group(proc)
                    return
                now = time.monotonic()
                if size != last_size:
                    last_size, last_change = size, now
                elif stall_seconds and last_size != baseline and now - last_change > stall_seconds:
                    state["stalled"] = True
                    _kill_group(proc)
                    return
        watcher = asyncio.ensure_future(_watch())
    try:
        stdout, stderr = await asyncio.wait_for(_communicate_capped(proc), timeout=timeout)
    except BaseException:
        _kill_group(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except Exception:
            pass
        raise
    finally:
        if watcher:
            watcher.cancel()
        _kill_group(proc)  # sweep children that outlived their parent
    if state["oversize"]:
        raise DirTooLarge()
    if state["stalled"]:
        raise DownloadStalled()
    return proc.returncode, stdout, stderr


async def _run_ffmpeg(cmd: list[str], timeout: float = FFMPEG_TIMEOUT):
    """Local ffmpeg run with a timeout, a slot and group kill. Returns (returncode, stdout, stderr);
    124 and a note in stderr when it timed out or no slot came free."""
    with _proc_stats_lock:
        _proc_stats["ffmpeg_started"] += 1
    try:
        async with _slot(_ffmpeg_slots, timeout):
            return await _run_tool(cmd, timeout, env=_tool_env())
    except (asyncio.TimeoutError, SlotBusy):
        logger.warning(f"ffmpeg timed out or no slot free: {' '.join(cmd[:6])}...")
        return 124, b"", b"ffmpeg timed out"
    except OSError as e:
        logger.error(f"Could not start ffmpeg: {e}")
        return 127, b"", b"ffmpeg could not be started"


def _atomic_write(path: str, text: str, keep_owner: bool = False) -> None:
    """Write through a temporary file and an atomic rename. The file is 0600 (mkstemp); keep_owner
    also gives it the uid/gid of the file it replaces, when we are allowed to (root in a container)."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".cookies-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if keep_owner:
                try:
                    old = os.stat(path)
                    os.fchown(f.fileno(), old.st_uid, old.st_gid)
                except (OSError, AttributeError):
                    pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _cookie_lines_ok(text: str, minimum: int = 1) -> bool:
    n = 0
    for line in text.splitlines():
        st = line.strip()
        if not st or (st.startswith("#") and not st.startswith("#HttpOnly_")):
            continue
        if len(line.rstrip("\r\n").split("\t")) < 7:
            return False
        n += 1
    return n >= minimum


def _cookie_line_domain(line: str):
    """Domain of a cookie line (without leading dot), or None for comments and blank lines."""
    st = line.strip()
    if st.startswith("#HttpOnly_"):
        st = st[len("#HttpOnly_"):]
    elif not st or st.startswith("#"):
        return None
    return st.split("\t", 1)[0].lstrip(".").lower()


def _cookie_domains(text: str) -> set:
    return {d for d in (_cookie_line_domain(l) for l in text.splitlines()) if d}


class _CookieCopy:
    """A per-run copy of data/cookies.txt for yt-dlp, so yt-dlp never writes the original (finding M6).

    commit() writes yt-dlp's refreshed cookies back, atomically and under the lock, but only when the
    original has not changed since the copy was made and the result is a complete cookie file."""

    def __init__(self, use_cookies: bool, source: str | None = None):
        self.source = source or COOKIES_PATH
        self.use = use_cookies
        self.path: str | None = None
        self._orig = ""
        self._sig = None

    def __enter__(self):
        if not self.use or not os.path.exists(self.source):
            return self
        with _cookie_lock:
            _sanitize_cookies_locked(self.source)
            st = os.stat(self.source)
            self._sig = (st.st_mtime_ns, st.st_size)
            with open(self.source, "r", encoding="utf-8", errors="replace") as f:
                self._orig = f.read()
        fd, self.path = tempfile.mkstemp(prefix="ytbot_ck_", suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(self._orig)
        return self

    def commit(self) -> bool:
        if not self.path:
            return False
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                new = f.read()
            if new == self._orig:
                return False
            known = _cookie_domains(self._orig)
            kept = []
            for line in new.splitlines(keepends=True):
                dom = _cookie_line_domain(line)
                if dom is not None and dom not in known:
                    continue  # a cookie some site set during the run: not stored, so the file cannot be grown from outside
                kept.append(line if line.endswith("\n") else line + "\n")
            new = "".join(kept)
            if new == self._orig:
                return False
            if not _cookie_lines_ok(new, minimum=max(1, sum(1 for l in self._orig.splitlines() if l.strip() and not l.startswith("#")) // 2)):
                return False
            with _cookie_lock:
                st = os.stat(self.source)
                if (st.st_mtime_ns, st.st_size) != self._sig:
                    return False  # replaced meanwhile (owner upload or another run): keep that one
                _atomic_write(self.source, new)
                st = os.stat(self.source)
                _cookie_sig[self.source] = (st.st_mtime_ns, st.st_size)
            return True
        except Exception as e:
            logger.debug(f"Could not store refreshed cookies: {e}")
            return False

    def __exit__(self, *exc):
        if self.path:
            try:
                os.unlink(self.path)
            except OSError:
                pass
        return False


async def _run_ytdlp(cmd: list[str], url: str, *, active_proxy: str | None, use_cookies: bool, timeout: float,
                     watch_dir: str | None = None, max_dir_bytes: int | None = None,
                     slot_wait: float | None = SLOT_WAIT_DOWNLOAD, long_transfer: bool = False):
    """Run yt-dlp for a URL: under the global slot, in its own process group, with every request
    going through the local filtering proxy (and from there to the configured upstream proxy, if
    any), with a per-run cookie copy. Returns (returncode, stdout, stderr).
    Raises SlotBusy, DirTooLarge, asyncio.TimeoutError."""
    try:
        if long_transfer:
            # /yts: one connection may legitimately carry up to YTS_MAX_BYTES for up to the download timeout
            proxy_url = netsafe.local_proxy_url(active_proxy, max_lifetime=YTS_DOWNLOAD_TIMEOUT + 60.0,
                                                max_conn_bytes=2 * YTS_MAX_BYTES)
        else:
            proxy_url = netsafe.local_proxy_url(active_proxy)
    except ValueError as e:
        logger.error(f"Unusable proxy setting, refusing to connect directly: {e}")
        raise RuntimeError("proxy configuration error") from e
    async with _slot(_ytdlp_slots, slot_wait):
        with _proc_stats_lock:
            _proc_stats["ytdlp_active"] += 1
            _proc_stats["ytdlp_started"] += 1
            _proc_stats["ytdlp_peak"] = max(_proc_stats["ytdlp_peak"], _proc_stats["ytdlp_active"])
        try:
            with _CookieCopy(use_cookies) as ck:
                full = list(cmd) + _pot_args() + ["--proxy", proxy_url]
                if watch_dir and not long_transfer:
                    full += _proxy_download_args(url, active_proxy)
                if os.path.exists(os.path.join(FFMPEG_GUARD_DIR, "ffprobe")):
                    full += ["--ffmpeg-location", FFMPEG_GUARD_DIR]
                if ck.path:
                    full += ["--cookies", ck.path]
                full.append(url)
                stall = PROXY_STALL_SECONDS if (active_proxy and watch_dir and not long_transfer) else None
                kind = _attempt_kind(cmd, long_transfer)
                channel = _stat_channel.get() or _channel_of(active_proxy, use_cookies)
                video_id = _stat_video_id(url)
                # DOWNLOAD_STREAM_RETRY: after a stream error the whole run is repeated on this channel (a new
                # yt-dlp process: new info, new media URL) before the caller goes to the next channel. The failed
                # first run is stored as "retried" (not a failure: left out of the success rate and of the
                # all-channels verdict), so a flaky stream that the repeat fixes is visible but never counts twice;
                # only the last run carries ok or the real failure class. Link info is never repeated.
                retries_left = _stream_retries(channel) if kind != "info" else 0
                while True:
                    started = time.monotonic()
                    try:
                        result = await _run_tool(full, timeout, env=_tool_env(proxy_url),
                                                 watch_dir=watch_dir, max_dir_bytes=max_dir_bytes, stall_seconds=stall)
                    except asyncio.TimeoutError:
                        _note_attempt(kind, video_id, channel, "timeout", started)
                        raise
                    except DownloadStalled:
                        if retries_left > 0:
                            retries_left -= 1
                            _note_attempt(kind, video_id, channel, "retried", started)
                            logger.info(f"Download of {video_id or 'a link'} stalled on {channel}; repeating once on the same channel")
                            continue
                        _note_attempt(kind, video_id, channel, "stall", started)
                        raise
                    except DirTooLarge:
                        _note_attempt(kind, video_id, channel, "size", started)
                        raise
                    ck.commit()
                    rc, out, err = result
                    err_text = err.decode(errors="replace")
                    if rc == 0:
                        # a run that printed nothing was filtered out by the size or duration limits
                        filtered = not out and err and _error_class(err_text) == "size"
                        outcome = "size" if filtered else "ok"
                    else:
                        if retries_left > 0 and _is_stream_error(err_text):
                            retries_left -= 1
                            _note_attempt(kind, video_id, channel, "retried", started)
                            logger.info(f"Stream error on {channel} for {video_id or 'a link'}; repeating once on the same channel")
                            continue
                        outcome = _error_class(err_text)
                    _note_attempt(kind, video_id, channel, outcome, started)
                    return result
        finally:
            with _proc_stats_lock:
                _proc_stats["ytdlp_active"] -= 1


# Errors shown to users are fixed texts; the raw yt-dlp / exception text stays in the log (finding L3).
_PUBLIC_ERRORS = (
    (("private video",), "Private video."),
    (("video unavailable", "this video is not available", "video is not available", "has been removed",
      "account associated with this video has been terminated"), "This video is not available."),
    (("sign in to confirm", "confirm you're not a bot", "confirm you’re not a bot", "sign in to confirm your age"),
     "YouTube asks to sign in (bot or age check). Try again later."),
    (("unsupported url",), "This link is not supported."),
    (("live event will begin", "premieres in", "this live event"), "This live stream or premiere is not available yet."),
    (("members-only", "join this channel"), "This video is for channel members only."),
    (("copyright",), "This video is blocked for copyright reasons."),
)
GENERIC_ERROR = "Download failed. Details are in the bot's log."
# YouTube limiting an address says "Video unavailable ... try again later"; it must not be shown (or classed) as a
# verdict about the video, so it gets its own text instead of the "not available" one.
RATELIMIT_ERROR = "YouTube is limiting requests from this address. Try again later."
BUSY_PREFIX = "The bot is busy"


def _public_error(err) -> str:
    """User-safe text for a yt-dlp error or exception: a known fixed message, or a generic one.
    Never the raw text (proxy hosts, file paths and tracebacks must not reach chats)."""
    text = str(err or "")
    if not text:
        return GENERIC_ERROR
    cleaned = _clean_error(text)
    if cleaned != text:
        return cleaned
    low = text.lower()
    if _error_class(text) == "ratelimit":
        return RATELIMIT_ERROR
    for needles, message in _PUBLIC_ERRORS:
        if any(n in low for n in needles):
            return message
    return GENERIC_ERROR


async def _fetch_video_info(video_id: str, use_cookies: bool = True, custom_proxy: str = None, player_client: str = None,
                            slot_wait: float | None = SLOT_WAIT_DOWNLOAD) -> tuple[dict | None, str | None]:
    """Fetch video metadata without downloading. Returns (info, error_msg)."""
    url = _make_yt_url(video_id)
    if _is_yandex_music_url(url):
        token = os.getenv("YANDEX_TOKEN")
        if not token:
            return None, "YANDEX_TOKEN is not set. Yandex Music now requires a token due to API changes. Please configure it in your .env."
        parsed = _parse_yandex_music_url(url)
        if not parsed:
            return None, "Invalid Yandex Music URL format."
        track_id, album_id = parsed
        try:
            loop = asyncio.get_event_loop()
            info = await loop.run_in_executor(None, _fetch_yandex_metadata, track_id, token)
            return info, None
        except Exception as e:
            logger.error(f"Yandex Music native info fetch failed: {e}")
            return None, "Yandex Music error: could not read the track (details are in the bot's log)."

    cmd = [
        "yt-dlp", "--no-playlist", "--dump-json", "--no-warnings",
        "--geo-bypass",
        "--js-runtimes", f"deno:{DENO_PATH}",
        "--no-cache-dir",
        "--no-config",
        "--add-header", "Accept-Language: en-US,en;q=0.9",
    ]
    cmd.extend(_youtube_extractor_args(video_id, player_client, custom_proxy, use_cookies))

    active_proxy = _get_active_proxy(url, custom_proxy)

    try:
        returncode, stdout, stderr = await _run_ytdlp(
            cmd, url, active_proxy=active_proxy, use_cookies=use_cookies,
            timeout=YTDLP_INFO_TIMEOUT, slot_wait=slot_wait)
        if returncode == 0 and stdout:
            return json.loads(stdout), None

        err = stderr.decode(errors='replace').strip()
        if not player_client and ("403" in err or "Forbidden" in err):
            logger.info(f"Received 403 Forbidden for info fetch on {video_id}. Retrying with mobile player_client...")
            return await _fetch_video_info(video_id, use_cookies=use_cookies, custom_proxy=custom_proxy, player_client="android,ios,web", slot_wait=slot_wait)

        logger.warning(f"yt-dlp info fetch failed for {video_id}: {err}")
        return None, _public_error(err)[:200]
    except SlotBusy:
        return None, "The bot is busy right now, please try again in a minute."
    except asyncio.TimeoutError:
        return None, "Timeout (30s)"
    except OutputTooLarge:
        logger.warning(f"Info fetch for {video_id} printed more than {TOOL_MAX_STDOUT_BYTES} bytes")
        return None, TOO_MUCH_DATA_ERROR
    except Exception as e:
        logger.error(f"Failed to fetch info for {video_id}: {e}")
        return None, _public_error(e)


# Names for DOWNLOAD_CONFIG_ORDER. A name is <proxy>[+cookies]; without "+cookies" the attempt sends none.
#   default: the proxy the bot would use anyway (PROXY; RU_PROXY / YANDEX_PROXY for Russian services; no proxy if unset)
#   direct:  no proxy at all, even when PROXY is set
#   ru:      RU_PROXY (skipped when it is not set)
#   backup:  BACKUP_PROXY (skipped when it is not set)
_CONFIG_SOURCES = ("default", "direct", "ru", "backup")
_CONFIG_NAMES = tuple(n for src in _CONFIG_SOURCES for n in (f"{src}+cookies", src))
_warned_config_names: set[str] = set()


def _parse_config_order(raw: str | None) -> list[str]:
    """Names from a DOWNLOAD_CONFIG_ORDER value, in order, duplicates dropped. Unknown names are
    ignored with one warning each. Empty or unset gives [] (= the built-in default order)."""
    names: list[str] = []
    for part in (raw or "").split(","):
        name = part.strip().lower().replace(" ", "")
        if not name:
            continue
        if name not in _CONFIG_NAMES:
            if name not in _warned_config_names:
                _warned_config_names.add(name)
                logger.warning(f"DOWNLOAD_CONFIG_ORDER: ignoring unknown name {name!r} (known: {', '.join(_CONFIG_NAMES)})")
            continue
        if name not in names:
            names.append(name)
    return names


def _default_fallback_configs(video_id: str | None, cookies_exist: bool) -> list[dict]:
    configs = []
    url = _make_yt_url(video_id) if video_id else ""
    is_ru = _is_ru_service_url(url)
    if is_ru and (RU_PROXY or YANDEX_PROXY):
        proxy_desc = "RU proxy"
    elif _is_yandex_url(url) and YANDEX_PROXY:
        proxy_desc = "Yandex proxy"
    else:
        proxy_desc = "default proxy"

    configs.append({"use_cookies": True, "proxy": None, "name": "default+cookies" if cookies_exist else "default",
                    "desc": f"{proxy_desc} with cookies" if cookies_exist else f"{proxy_desc} without cookies"})
    if cookies_exist:
        configs.append({"use_cookies": False, "proxy": None, "name": "default", "desc": f"{proxy_desc} without cookies"})
    if BACKUP_PROXY:
        configs.append({"use_cookies": False, "proxy": BACKUP_PROXY, "name": "backup", "desc": "backup proxy without cookies"})
        if cookies_exist:
            configs.append({"use_cookies": True, "proxy": BACKUP_PROXY, "name": "backup+cookies", "desc": "backup proxy with cookies"})
    return configs


def _ordered_fallback_configs(order: list[str], video_id: str | None, cookies_exist: bool) -> list[dict]:
    configs = []
    default_cfgs = _default_fallback_configs(video_id, cookies_exist)
    default_label = default_cfgs[0]["desc"].rsplit(" ", 2)[0]  # e.g. "default proxy", "RU proxy"
    for name in order:
        src, _, suffix = name.partition("+")
        cookies = suffix == "cookies"
        if cookies and not cookies_exist:
            continue
        if src == "default":
            proxy, label = None, default_label
        elif src == "direct":
            proxy, label = "", "direct (no proxy)"
        elif src == "ru":
            if not RU_PROXY:
                continue
            proxy, label = RU_PROXY, "RU proxy"
        else:
            if not BACKUP_PROXY:
                continue
            proxy, label = BACKUP_PROXY, "backup proxy"
        configs.append({"use_cookies": cookies, "proxy": proxy, "name": name,
                        "desc": f"{label} {'with' if cookies else 'without'} cookies"})
    return configs


def _get_fallback_configs(video_id: str = None) -> list[dict]:
    cookies_exist = os.path.exists(os.path.join("data", "cookies.txt"))
    order = _parse_config_order(os.getenv("DOWNLOAD_CONFIG_ORDER"))
    if order:
        configs = _ordered_fallback_configs(order, video_id, cookies_exist)
        if configs:
            return configs
        logger.warning("DOWNLOAD_CONFIG_ORDER leaves no usable configuration (missing proxy or cookies); using the default order")
    return _default_fallback_configs(video_id, cookies_exist)


async def _fetch_video_info_with_fallback(video_id: str, budget: float | None = None,
                                          slot_wait: float | None = SLOT_WAIT_DOWNLOAD,
                                          count_failure: bool = True) -> tuple[dict | None, str | None, int]:
    """Fetch video metadata with cookie/proxy fallback attempts. Returns (info, error_msg, successful_config_idx).

    budget: stop trying further configurations after this many seconds (link info uses it).
    count_failure=False: a failure is not a lost request (the file is already in the cache; only the caption needs info)."""
    configs = _get_fallback_configs(video_id)
    _begin_request()
    info = None
    error = None
    successful_idx = 0
    started = time.monotonic()

    for idx, cfg in enumerate(configs):
        if budget is not None and idx > 0 and time.monotonic() - started > budget:
            logger.info(f"Info fetch budget of {budget}s used up for {video_id}; not trying more configurations")
            break
        _stat_channel.set(cfg.get("name"))
        info, error = await _fetch_video_info(video_id, use_cookies=cfg["use_cookies"], custom_proxy=cfg["proxy"], slot_wait=slot_wait)
        if info:
            # Yandex Music is read through its own proxy whatever the channel
            info["_bot_channel"] = None if info.get("extractor") == "yandexmusic" else cfg.get("name")
            successful_idx = idx
            break
        else:
            logger.info(f"Failed to fetch video info using {cfg['desc']}: {error}. Trying next config...")
            if error and _is_video_error(error):
                logger.info(f"Fast-failing video info fallback search, the error is about the video: {error}")
                break
            if error and (error.startswith("The bot is busy") or _is_limit_refusal(error)):
                break
    else:
        if not info and configs and count_failure:
            _note_all_failed("info", video_id)  # every channel was tried and none answered
    _stat_channel.set(None)

    return info, error, successful_idx


SECTION_LOCAL_NOTE = "ffmpeg exited with code (section skipped on this channel: DOWNLOAD_SECTION_LOCAL)"


def _section_fallback_error(err: str) -> bool:
    """A failed section download that the full download plus a local cut can answer."""
    low = err.lower()
    return "ffmpeg exited with code" in low or "403" in err or "forbidden" in low or "requested format is not available" in low


def _log_attempt_failure(kind: str, video_id: str, err: str) -> None:
    """First 300 characters of yt-dlp's stderr, so the next problem is visible in the log. URL user
    info (proxy credentials) is removed; cookies are never in stderr."""
    text = re.sub(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]*@", r"\1***@", err or "")
    logger.warning(f"yt-dlp {kind} attempt failed for {video_id}: {text[:300]}")


def _mobile_client_retry_useful(err: str, start_time, end_time) -> bool:
    """Whether a failed yt-dlp run is worth one retry with the mobile player clients.

    A failed section download (ffmpeg exit code, 403 on the media URL) is not a player-client problem:
    ffmpeg fetched the media URL and was refused (typically through a proxy). It has already been
    answered with the full download plus a local cut, and the mobile clients only turn that into
    "Requested format is not available", so it is not retried."""
    low = err.lower()
    if start_time is not None or end_time is not None:
        if _section_fallback_error(err):
            return False
    return "403" in err or "forbidden" in low or "ffmpeg exited with code" in low or "requested format is not available" in low


async def _download_video(video_id: str, output_dir: str, max_height: int = 480, start_time: int = None, end_time: int = None, use_cookies: bool = True, custom_proxy: str = None, player_client: str = None) -> tuple[str | None, dict | None, str | None]:
    """Download video. Returns (filepath, info_dict, error_string)."""
    safe_id = _get_cache_id(video_id)
    out_template = os.path.join(output_dir, f"{safe_id}.%(ext)s")
    
    if start_time is not None or end_time is not None:
        if max_height >= 360:
            # Format 18 is YouTube's progressive 360p MP4: one stream, so section
            # downloads are fast and reliable.
            video_format = f"18/b[height<={max_height}]/bv[height<={max_height}]+ba/b/best"
        else:
            # Lower-resolution retry after a section came out over the size limit.
            # Format 18 is 360p, so keeping it first would download the same file again.
            video_format = f"bv[height<={max_height}][ext=mp4]+ba[ext=m4a]/bv[height<={max_height}]+ba/b[height<={max_height}]/18/b/best"
    else:
        video_format = f"bv[height<={max_height}]+ba/b[height<={max_height}]/bv*+ba/b/best"

    cmd = [
        "yt-dlp",
        "--no-playlist",
        "-f", video_format,
    ]
    if not start_time and not end_time:
        cmd.extend([
            "--match-filter", f"duration<=?{MAX_DURATION_VIDEO}",
            "--max-filesize", f"{MAX_FILESIZE_MB}M",
        ])
    else:
        s_val = start_time if start_time is not None else 0
        e_val = end_time if end_time is not None else "inf"
        # --max-filesize would compare the size of the whole video, not of the section, so a section
        # is capped by the directory watchdog (MAX_VIDEO_DIR_BYTES) and the timeout instead.
        cmd.extend(["--download-sections", f"*{s_val}-{e_val}"])

    cmd.extend([
        "--merge-output-format", "mp4",
        "--no-abort-on-error",
        "--ignore-errors",
        "--no-warnings",
        "--geo-bypass",
        "--js-runtimes", f"deno:{DENO_PATH}",
        "--no-cache-dir",
        "--no-config",
        "--add-header", "Accept-Language: en-US,en;q=0.9",
        "--print-json",
        "-o", out_template,
    ])
    # yt-dlp's own default clients, sections included: forcing android/ios for sections gives 403 or
    # "Requested format is not available" without cookies and PO tokens. Mobile clients are only the
    # retry (player_client passed in).
    cmd.extend(_youtube_extractor_args(video_id, player_client, custom_proxy, use_cookies))
    
    url = _make_yt_url(video_id)
    active_proxy = _get_active_proxy(url, custom_proxy)

    is_section = start_time is not None or end_time is not None
    local_section = is_section and _section_local(_current_channel(active_proxy, use_cookies))
    base_err = None
    try:
        if local_section:
            # this channel does not run ffmpeg sections (they never worked through it): no run, no attempt row;
            # the full download below is the attempt, and the cut is local
            returncode, stdout, stderr = 1, b"", SECTION_LOCAL_NOTE.encode()
        else:
            returncode, stdout, stderr = await _run_ytdlp(
                cmd, url, active_proxy=active_proxy, use_cookies=use_cookies, timeout=YTDLP_DOWNLOAD_TIMEOUT,
                watch_dir=output_dir, max_dir_bytes=MAX_VIDEO_DIR_BYTES)

        if returncode != 0:
            err = stderr.decode(errors='replace').strip()
            if not local_section:
                _log_attempt_failure("video", video_id, err)
            if (start_time is not None or end_time is not None) and _section_fallback_error(err):
                clean_base = _get_base_video_id(video_id)
                logger.info(f"Video section download failed for {video_id} ({err[:100]}). Falling back to local trim from base video {clean_base}...")
                cached_base = _find_cached_file(clean_base, "video")
                base_info = None
                if not cached_base:
                    base_path, base_info, base_err = await _download_video(
                        clean_base, output_dir, max_height,
                        start_time=None, end_time=None,
                        use_cookies=use_cookies, custom_proxy=custom_proxy,
                        player_client=player_client
                    )
                    if base_path and os.path.exists(base_path):
                        cached_base = base_path
                
                if cached_base and os.path.exists(cached_base):
                    safe_id = _get_cache_id(video_id)
                    sliced_path = os.path.join(output_dir, f"{safe_id}.mp4")
                    trim_cmd = ["ffmpeg", "-y", "-nostdin"]
                    if start_time is not None:
                        trim_cmd.extend(["-ss", str(start_time)])
                    trim_cmd.extend(["-i", cached_base])
                    if end_time is not None:
                        trim_duration = end_time - (start_time or 0)
                        trim_cmd.extend(["-t", str(trim_duration)])
                    trim_cmd.extend(["-c", "copy", sliced_path])
                    
                    logger.info(f"Trimming video section {start_time or 0}-{end_time or 'inf'} locally using ffmpeg: {' '.join(trim_cmd)}")
                    trim_rc, _, _ = await _run_ffmpeg(trim_cmd)
                    if trim_rc == 0 and os.path.exists(sliced_path):
                        size = os.path.getsize(sliced_path)
                        if size > MAX_FILESIZE_BYTES:
                            os.remove(sliced_path)
                            return None, base_info, f"📦 Video exceeds {MAX_FILESIZE_MB} MB size limit"
                        return sliced_path, base_info, None

            if local_section:
                return None, base_info, base_err or "Download failed: file not found"

            if not player_client and _mobile_client_retry_useful(err, start_time, end_time):
                logger.info(f"Received 403/format/ffmpeg issue downloading video for {video_id}. Retrying with mobile player_client...")
                return await _download_video(video_id, output_dir, max_height, start_time, end_time, use_cookies=use_cookies, custom_proxy=custom_proxy, player_client="android,ios,web")

            if "duration" in err.lower() or "filter" in err.lower():
                return None, None, f"⏱ Video is longer than {MAX_DURATION_VIDEO // 60} minutes"
            if "max-filesize" in err.lower() or "filesize" in err.lower():
                return None, None, f"📦 Video exceeds {MAX_FILESIZE_MB} MB size limit"
            
            logger.warning(f"Download failed for {video_id}: {err}")
            return None, None, f"yt-dlp error: {_public_error(err)[:200]}"

        if not stdout:
            err = stderr.decode(errors='replace').strip()
            logger.warning(f"yt-dlp video returned no stdout for {video_id}. Stderr: {err}")
            
            if "filesize" in err.lower():
                return None, None, f"📦 Video exceeds {MAX_FILESIZE_MB} MB size limit"
            if "duration" in err.lower():
                return None, None, f"⏱ Video is longer than {MAX_DURATION_VIDEO // 60} minutes"
            if err:
                return None, None, f"yt-dlp error: {_public_error(err)[:200]}"
            
            return None, None, "⚠️ Video was filtered out (possibly too large or restricted)"

        info = json.loads(stdout) if stdout else {}
        filepath = info.get("_filename") or info.get("filename")
        if filepath and not _is_inside(filepath, output_dir):
            filepath = None
        if not filepath or not os.path.exists(filepath):
            if filepath:
                base = os.path.splitext(filepath)[0]
                for ext in ['.mp4', '.mkv', '.webm']:
                    candidate = base + ext
                    if os.path.exists(candidate):
                        filepath = candidate
                        break
            if not filepath or not os.path.exists(filepath):
                search_prefix = video_id
                if video_id.startswith("http://") or video_id.startswith("https://"):
                    m = YT_URL_RE.search(video_id)
                    search_prefix = m.group(1) if m else None
                filepath = _find_file_in_dir(output_dir, ['.mp4', '.mkv', '.webm'], prefix=search_prefix)
        if filepath and os.path.exists(filepath):
            size = os.path.getsize(filepath)
            if size > MAX_FILESIZE_BYTES:
                os.remove(filepath)
                return None, info, f"📦 Video exceeds {MAX_FILESIZE_MB} MB size limit"
            return filepath, info, None
        
        # Check if there is a partial file indicating a size limit abort
        search_prefix = video_id
        if video_id.startswith("http://") or video_id.startswith("https://"):
            m = YT_URL_RE.search(video_id)
            search_prefix = m.group(1) if m else None
        
        if search_prefix:
            for f in os.listdir(output_dir):
                if f.lower().startswith(search_prefix.lower()) and (f.lower().endswith('.part') or f.lower().endswith('.ytdl')):
                    return None, info, f"📦 Video exceeds {MAX_FILESIZE_MB} MB size limit"
        
        logger.error(f"Video file not found for {video_id}. Expected: {filepath}. Dir contents: {os.listdir(output_dir)}")
        return None, info, "Download completed but file not found"
    except asyncio.TimeoutError:
        return None, None, "⏱ Download timed out (5 min limit)"
    except DownloadStalled:
        logger.warning(f"Download of {video_id} through a proxy stalled: no data for {PROXY_STALL_SECONDS} s")
        return None, None, f"⏱ Download stalled (no data for {PROXY_STALL_SECONDS} s)"
    except OutputTooLarge:
        logger.warning(f"Video download of {video_id} printed more than {TOOL_MAX_STDOUT_BYTES} bytes")
        return None, None, TOO_MUCH_DATA_ERROR
    except DirTooLarge:
        logger.warning(f"Video download of {video_id} killed: more than {MAX_VIDEO_DIR_BYTES // (1024 * 1024)} MB on disk")
        return None, None, f"📦 Video exceeds {MAX_FILESIZE_MB} MB size limit"
    except SlotBusy:
        return None, None, "The bot is busy right now, please try again in a minute."
    except Exception as e:
        logger.error(f"Error in _download_video for {video_id}: {e}")
        return None, None, f"Error: {_public_error(e)}"


def _extract_clean_lyrics(raw_content: str) -> str:
    """Extract clean plain-text lyrics from VTT, SRT, or LRC subtitle content."""
    if not raw_content:
        return ""
    lines = []
    prev_line = None
    for line in raw_content.splitlines():
        line = line.strip()
        if not line or line.startswith('WEBVTT') or line.startswith('Kind:') or line.startswith('Language:') or line.startswith('NOTE'):
            continue
        if re.match(r'^\d+$', line):
            continue
        # Remove timestamps: [00:12.34], 00:00:01.000 --> 00:00:04.000
        line = re.sub(r'\[\d{2}:\d{2}[\.:]\d{2,3}\]', '', line)
        line = re.sub(r'\d{2}:\d{2}:\d{2}[\.,]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[\.,]\d{3}.*', '', line)
        # Remove HTML tags & karaoke timing tags like <00:00:01.000>
        line = re.sub(r'<[^>]+>', '', line)
        line = line.strip()
        if line and line != prev_line:
            lines.append(line)
            prev_line = line
    return '\n'.join(lines)


def _convert_subtitles_to_lrc(sub_content: str) -> str:
    """Convert VTT / SRT / LRC content to normalized synchronized LRC format."""
    if not sub_content:
        return ""
    # If already standard LRC format (has lines starting with [mm:ss.xx])
    lrc_pattern = re.compile(r'\[\d{2}:\d{2}[\.:]\d{2,3}\]')
    if lrc_pattern.search(sub_content) and "-->" not in sub_content:
        clean_lrc = []
        for line in sub_content.splitlines():
            line = line.strip()
            if line:
                clean_lrc.append(line)
        return '\n'.join(clean_lrc)
    
    # Parse VTT / SRT cues
    lrc_lines = []
    blocks = re.split(r'\n\s*\n', sub_content.strip())
    for block in blocks:
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if not lines:
            continue
        ts_match = None
        text_lines = []
        for l in lines:
            m = re.search(r'(\d{2}):(\d{2}):(\d{2})[\.,](\d{2,3})\s*-->', l)
            if m:
                hours, minutes, seconds, ms = m.groups()
                total_min = int(hours) * 60 + int(minutes)
                hundredths = int(ms[:2])
                ts_match = f"[{total_min:02d}:{int(seconds):02d}.{hundredths:02d}]"
            elif not l.startswith('WEBVTT') and not l.startswith('Kind:') and not l.startswith('Language:') and not re.match(r'^\d+$', l):
                cleaned = re.sub(r'<[^>]+>', '', l).strip()
                if cleaned:
                    text_lines.append(cleaned)
        if ts_match and text_lines:
            lrc_lines.append(f"{ts_match} {' '.join(text_lines)}")
    return '\n'.join(lrc_lines)


def _slice_lrc(lrc_content: str, start_sec: float, end_sec: float | None = None) -> str:
    """Slice synchronized LRC lines between start_sec and end_sec, re-zeroing timestamps to track start."""
    if not lrc_content:
        return ""
    timestamp_pattern = re.compile(r"\[(\d{1,3}):(\d{2})(?:[\.:](\d{1,3}))?\]")
    out_lines = []
    for line in lrc_content.splitlines():
        m = timestamp_pattern.search(line)
        if not m:
            continue
        mins = int(m.group(1))
        secs = int(m.group(2))
        ms = int(m.group(3) or 0)
        total_s = mins * 60 + secs + (ms / 1000 if len(m.group(3) or "") == 3 else ms / 100)
        
        if total_s >= start_sec and (end_sec is None or total_s <= end_sec):
            new_s = total_s - start_sec
            new_mins = int(new_s // 60)
            new_secs = int(new_s % 60)
            new_ms = int((new_s - int(new_s)) * 100)
            text = timestamp_pattern.sub("", line).strip()
            if text:
                out_lines.append(f"[{new_mins:02d}:{new_secs:02d}.{new_ms:02d}] {text}")
    return "\n".join(out_lines)


def _embed_lyrics_in_audio(audio_path: str, lyrics_text: str):
    """Embed lyrics into audio metadata tags (Vorbis comment for Opus/FLAC, USLT for MP3, ©lyr for MP4/M4A)."""
    if not lyrics_text or not audio_path or not os.path.exists(audio_path):
        return
    try:
        import mutagen
        ext = os.path.splitext(audio_path)[1].lower()
        if ext in (".opus", ".ogg"):
            from mutagen.oggopus import OggOpus
            audio = OggOpus(audio_path)
            audio["lyrics"] = lyrics_text
            audio["unsyncedlyrics"] = lyrics_text
            audio.save()
            logger.info(f"Embedded lyrics into Opus Vorbis comments: {audio_path}")
        elif ext == ".mp3":
            from mutagen.id3 import ID3, USLT, ID3NoHeaderError
            try:
                tags = ID3(audio_path)
            except ID3NoHeaderError:
                tags = ID3()
            tags.delall("USLT")
            tags.add(USLT(encoding=3, lang='eng', desc='', text=lyrics_text))
            tags.save(audio_path)
            logger.info(f"Embedded lyrics into MP3 ID3 USLT tag: {audio_path}")
        elif ext in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4
            audio = MP4(audio_path)
            audio["\xa9lyr"] = lyrics_text
            audio.save()
            logger.info(f"Embedded lyrics into MP4/M4A tag: {audio_path}")
        elif ext == ".flac":
            from mutagen.flac import FLAC
            audio = FLAC(audio_path)
            audio["lyrics"] = lyrics_text
            audio.save()
            logger.info(f"Embedded lyrics into FLAC tag: {audio_path}")
    except Exception as e:
        logger.warning(f"Could not embed lyrics into {audio_path}: {e}")


def _tag_audio_file(filepath: str, info: dict, webpage_url: str = None):
    """Embed comprehensive metadata tags (Title, Artist, Album, Album Artist, Year, Cover Art, URL, Lyrics) into audio file."""
    if not filepath or not os.path.exists(filepath) or not info:
        return
    try:
        import mutagen
        ext = os.path.splitext(filepath)[1].lower()
        title = info.get("track") or info.get("title") or ""
        artist = info.get("artist") or info.get("uploader") or info.get("channel") or info.get("creator") or ""
        album = info.get("album") or "Singles"
        year = str(info.get("release_year") or info.get("year") or "")
        lyrics = info.get("lyrics") or ""
        url = webpage_url or info.get("webpage_url") or ""
        track_num = info.get("track_number")
        total_tracks = info.get("total_tracks")

        # Fetch cover bytes if thumbnail URL is provided
        cover_bytes = None
        thumbnail_url = info.get("thumbnail")
        if thumbnail_url and (thumbnail_url.startswith("http://") or thumbnail_url.startswith("https://")):
            try:
                data = _http_fetch(thumbnail_url, max_bytes=COVER_MAX_BYTES, total_timeout=15.0,
                                   upstream=_channel_proxy(info.get("_bot_channel"), url),
                                   headers={'User-Agent': 'DeltaChatYTBot/1.0'})
                cover_bytes = data if _looks_like_image(data) else None
            except Exception as e:
                logger.debug(f"Could not download thumbnail for audio tagging from {thumbnail_url}: {e}")

        if ext == ".mp3":
            from mutagen.id3 import ID3, TIT2, TPE1, TPE2, TALB, TDRC, COMM, APIC, USLT, TRCK, ID3NoHeaderError
            try:
                tags = ID3(filepath)
            except ID3NoHeaderError:
                tags = ID3()
            if title:
                tags["TIT2"] = TIT2(encoding=3, text=title)
            if artist:
                tags["TPE1"] = TPE1(encoding=3, text=artist)
                tags["TPE2"] = TPE2(encoding=3, text=artist)  # Album Artist
            if album:
                tags["TALB"] = TALB(encoding=3, text=album)
            if year:
                tags["TDRC"] = TDRC(encoding=3, text=year)
            if track_num:
                trck_str = f"{track_num}/{total_tracks}" if total_tracks else str(track_num)
                tags["TRCK"] = TRCK(encoding=3, text=trck_str)
            if url:
                tags["COMM:desc:eng"] = COMM(encoding=3, lang='eng', desc='description', text=url)
                tags["COMM::eng"] = COMM(encoding=3, lang='eng', desc='', text=url)
            if lyrics:
                tags.delall("USLT")
                tags.add(USLT(encoding=3, lang='eng', desc='', text=lyrics))
            if cover_bytes:
                tags.delall("APIC")
                tags.add(APIC(
                    encoding=3,
                    mime='image/jpeg',
                    type=3,  # Front cover
                    desc='Cover',
                    data=cover_bytes
                ))
            tags.save(filepath, v2_version=3)
            logger.info(f"Successfully tagged MP3 with ID3v2.3: {filepath}")

        elif ext in (".opus", ".ogg"):
            from mutagen.oggopus import OggOpus
            from mutagen.flac import Picture
            import base64
            audio = OggOpus(filepath)
            if title:
                audio["title"] = title
            if artist:
                audio["artist"] = artist
                audio["albumartist"] = artist
            if album:
                audio["album"] = album
            if year:
                audio["date"] = year
            if track_num:
                audio["tracknumber"] = str(track_num)
                if total_tracks:
                    audio["tracktotal"] = str(total_tracks)
            if url:
                audio["description"] = url
                audio["comment"] = url
            if lyrics:
                audio["lyrics"] = lyrics
                audio["unsyncedlyrics"] = lyrics
            if cover_bytes:
                try:
                    pic = Picture()
                    pic.data = cover_bytes
                    pic.type = 3
                    pic.mime = "image/jpeg"
                    pic.desc = "Cover"
                    audio["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
                except Exception as e:
                    logger.debug(f"Could not embed picture in Vorbis comments: {e}")
            audio.save()
            logger.info(f"Successfully tagged Opus with Vorbis comments: {filepath}")

        elif ext in (".m4a", ".mp4"):
            from mutagen.mp4 import MP4, MP4Cover
            audio = MP4(filepath)
            if title:
                audio["\xa9nam"] = title
            if artist:
                audio["\xa9ART"] = artist
                audio["aART"] = artist
            if album:
                audio["\xa9alb"] = album
            if year:
                audio["\xa9day"] = year
            if track_num:
                try:
                    audio["trkn"] = [(int(track_num), int(total_tracks or 0))]
                except Exception:
                    pass
            if url:
                audio["\xa9des"] = url
                audio["\xa9cmt"] = url
            if lyrics:
                audio["\xa9lyr"] = lyrics
            if cover_bytes:
                audio["covr"] = [MP4Cover(cover_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
            audio.save()
            logger.info(f"Successfully tagged MP4/M4A: {filepath}")

        elif ext == ".flac":
            from mutagen.flac import FLAC, Picture
            audio = FLAC(filepath)
            if title:
                audio["title"] = title
            if artist:
                audio["artist"] = artist
                audio["albumartist"] = artist
            if album:
                audio["album"] = album
            if year:
                audio["date"] = year
            if track_num:
                audio["tracknumber"] = str(track_num)
                if total_tracks:
                    audio["tracktotal"] = str(total_tracks)
            if url:
                audio["description"] = url
                audio["comment"] = url
            if lyrics:
                audio["lyrics"] = lyrics
            if cover_bytes:
                pic = Picture()
                pic.data = cover_bytes
                pic.type = 3
                pic.mime = "image/jpeg"
                pic.desc = "Cover"
                audio.add_picture(pic)
            audio.save()
            logger.info(f"Successfully tagged FLAC: {filepath}")

    except Exception as e:
        logger.warning(f"Error tagging audio file {filepath}: {e}")


def _process_subtitles_and_lyrics(output_dir: str, safe_id: str, audio_path: str, embed_lyrics: bool = True) -> tuple[str | None, str | None]:
    """
    Discovers downloaded subtitles in output_dir, converts to standardized .lrc,
    and optionally embeds clean lyrics text into audio_path.
    Returns (lrc_filepath, clean_lyrics_text).
    """
    sub_files = []
    if os.path.exists(output_dir):
        for fname in os.listdir(output_dir):
            if fname.startswith(safe_id) and (fname.endswith('.lrc') or fname.endswith('.vtt') or fname.endswith('.srt')):
                sub_files.append(os.path.join(output_dir, fname))
            
    if not sub_files:
        return None, None
        
    chosen_sub = sub_files[0]
    for s in sub_files:
        if s.endswith('.lrc'):
            chosen_sub = s
            break
            
    try:
        with open(chosen_sub, 'r', encoding='utf-8', errors='ignore') as f:
            raw_content = f.read()
            
        clean_lyrics = _extract_clean_lyrics(raw_content)
        lrc_content = _convert_subtitles_to_lrc(raw_content)
        
        lrc_path = os.path.join(output_dir, f"{safe_id}.lrc")
        if lrc_content:
            with open(lrc_path, 'w', encoding='utf-8') as f:
                f.write(lrc_content)
                
        if embed_lyrics and clean_lyrics and audio_path and os.path.exists(audio_path):
            _embed_lyrics_in_audio(audio_path, clean_lyrics)
            
        return lrc_path if os.path.exists(lrc_path) else chosen_sub, clean_lyrics
    except Exception as e:
        logger.warning(f"Error processing subtitles for {safe_id}: {e}")
        return None, None


async def _download_audio(video_id: str, output_dir: str, duration: int, start_time: int = None, end_time: int = None, use_cookies: bool = True, custom_proxy: str = None, player_client: str = None, for_slicing: bool = False) -> tuple[str | None, dict | None, str | None]:
    url = _make_yt_url(video_id)
    if _is_yandex_music_url(url):
        token = os.getenv("YANDEX_TOKEN")
        if not token:
            return None, None, "YANDEX_TOKEN is not set. Yandex Music now requires a token due to API changes. Please configure it in your .env."
        parsed = _parse_yandex_music_url(url)
        if not parsed:
            return None, None, "Invalid Yandex Music URL format."
        track_id, album_id = parsed
        safe_id = _get_cache_id(video_id)
        final_filepath = os.path.join(output_dir, f"{safe_id}.mp3")
        try:
            loop = asyncio.get_event_loop()
            info = await loop.run_in_executor(None, _fetch_yandex_metadata, track_id, token)
            # the whole track is fetched even for a section of it, into memory by the library: limit it first
            cut = for_slicing or start_time is not None or end_time is not None
            max_seconds = MAX_BASE_AUDIO_SECONDS if cut else YANDEX_MAX_TRACK_SECONDS
            max_source_mb = MAX_BASE_AUDIO_MB if cut else MAX_AUDIO_SOURCE_MB
            if (info.get("duration") or 0) > max_seconds:
                return None, None, f"⏱ Audio is longer than {max_seconds // 60} minutes"
            async with _slot(_ytdlp_slots, SLOT_WAIT_DOWNLOAD):
                await loop.run_in_executor(None, _download_yandex_track, track_id, token, final_filepath)
            filepath = final_filepath
            if os.path.getsize(filepath) > max_source_mb * 1024 * 1024:
                os.remove(filepath)
                return None, info, f"📦 Audio file exceeds {MAX_FILESIZE_MB} MB"
            
            # If duration is long (> 10 min), transcode to mono/opus at 64k to save bandwidth/size
            if duration > 600:
                opus_filepath = os.path.join(output_dir, f"{safe_id}.opus")
                transcode_cmd = [
                    "ffmpeg", "-y", "-nostdin",
                    "-i", filepath,
                    "-ac", "1", "-ar", "24000", "-b:a", "64k",
                    "-c:a", "libopus",
                    opus_filepath
                ]
                tc_rc, _, _ = await _run_ffmpeg(transcode_cmd)
                if tc_rc != 0 and os.path.exists(opus_filepath):
                    os.remove(opus_filepath)  # partial output of a failed or timed-out run: keep the original
                if os.path.exists(opus_filepath):
                    try:
                        os.remove(filepath)
                    except:
                        pass
                    filepath = opus_filepath

            # If trimming was requested, trim now
            if start_time or end_time:
                ext = os.path.splitext(filepath)[1]
                trimmed_filepath = os.path.join(output_dir, f"{safe_id}_trimmed{ext}")
                trim_cmd = ["ffmpeg", "-y", "-nostdin"]
                if start_time:
                    trim_cmd.extend(["-ss", str(start_time)])
                trim_cmd.extend(["-i", filepath])
                trim_duration = None
                if end_time:
                    trim_duration = end_time - (start_time or 0)
                if trim_duration is not None:
                    trim_cmd.extend(["-t", str(trim_duration)])
                trim_cmd.extend([
                    "-c", "copy" if ext != ".opus" else "libopus",
                    trimmed_filepath
                ])
                trim_rc, _, _ = await _run_ffmpeg(trim_cmd)
                if trim_rc != 0 and os.path.exists(trimmed_filepath):
                    os.remove(trimmed_filepath)
                if os.path.exists(trimmed_filepath):
                    try:
                        os.remove(filepath)
                    except:
                        pass
                    filepath = trimmed_filepath

            # Tag the audio file with Title, Artist, Album, Album Artist, Year, Cover Art, URL, Lyrics
            _tag_audio_file(filepath, info, webpage_url=url)
            
            # If lyrics are present from Yandex Music, also generate companion .lrc file in output_dir
            if info.get("lyrics"):
                lrc_path = os.path.join(output_dir, f"{safe_id}.lrc")
                if not os.path.exists(lrc_path):
                    lrc_content = _convert_subtitles_to_lrc(info["lyrics"])
                    if lrc_content:
                        with open(lrc_path, "w", encoding="utf-8") as f:
                            f.write(lrc_content)

            if not for_slicing and os.path.getsize(filepath) > MAX_FILESIZE_BYTES:
                os.remove(filepath)
                return None, info, f"📦 Audio file exceeds {MAX_FILESIZE_MB} MB"
            return filepath, info, None
        except SlotBusy:
            return None, None, "The bot is busy right now, please try again in a minute."
        except Exception as e:
            logger.error(f"Yandex Music native download failed: {e}")
            return None, None, "Yandex Music error: could not download the track (details are in the bot's log)."

    safe_id = _get_cache_id(video_id)

    # If a section is requested (start_time or end_time specified), slice locally from base audio in cache
    if start_time is not None or end_time is not None:
        clean_base = _get_base_video_id(video_id)
        cached_base = _find_cached_file(clean_base, "audio")
        base_info = None
        base_err = None
        if not cached_base and duration and duration > MAX_BASE_AUDIO_SECONDS:
            return None, None, f"⏱ This recording is too long to cut sections from (limit {MAX_BASE_AUDIO_SECONDS // 3600} hours)"
        if not cached_base:
            logger.info(f"Base audio not found in cache for {clean_base}. Downloading full audio for slicing...")
            # Sections of one recording share one base download. It goes to its own temporary directory
            # (so the size watchdog sees only this download), then into the cache.
            with get_download_lock(clean_base + "audio_base"):
                cached_base = _find_cached_file(clean_base, "audio")
                if not cached_base:
                    os.makedirs(CACHE_DIR, exist_ok=True)
                    base_dir = tempfile.mkdtemp(prefix="ytbot_base_")
                    try:
                        base_path, base_info, base_err = await _download_audio(
                            clean_base, base_dir, max(duration, 7200),
                            start_time=None, end_time=None,
                            use_cookies=use_cookies, custom_proxy=custom_proxy,
                            player_client=player_client,
                            for_slicing=True
                        )
                        if base_path and os.path.exists(base_path):
                            base_id = _get_cache_id(clean_base)
                            cached_base = os.path.join(CACHE_DIR, f"{base_id}{os.path.splitext(base_path)[1].lower()}")
                            shutil.move(base_path, cached_base)
                            base_lrc = os.path.join(base_dir, f"{base_id}.lrc")
                            if os.path.exists(base_lrc):
                                shutil.move(base_lrc, os.path.join(CACHE_DIR, f"{base_id}.lrc"))
                            _trim_cache_size()
                            if base_info:
                                try:
                                    info_json = _info_cache_json(base_info)
                                    if info_json:
                                        database.set_cached_info(clean_base, info_json, "")
                                except Exception:
                                    pass
                    finally:
                        shutil.rmtree(base_dir, ignore_errors=True)
        
        if cached_base and os.path.exists(cached_base):
            ext = os.path.splitext(cached_base)[1].lower()
            sliced_path = os.path.join(output_dir, f"{safe_id}{ext}")
            trim_cmd = ["ffmpeg", "-y", "-nostdin", "-ss", str(start_time or 0), "-i", cached_base]
            if end_time is not None:
                trim_duration = end_time - (start_time or 0)
                trim_cmd.extend(["-t", str(trim_duration)])
            trim_cmd.extend(["-c", "copy", sliced_path])
            
            logger.info(f"Slicing audio for {video_id} locally using ffmpeg: {' '.join(trim_cmd)}")
            trim_rc, _, trim_err = await _run_ffmpeg(trim_cmd)
            fb_err = b""
            slice_ok = trim_rc == 0
            if trim_rc != 0 or not os.path.exists(sliced_path) or os.path.getsize(sliced_path) == 0:
                # Fallback to audio transcode if stream copy fails
                logger.info(f"Stream copy trimming failed for {video_id}, retrying with audio transcode...")
                codec = "libopus" if ext == ".opus" else ("aac" if ext == ".m4a" else "copy")
                fb_cmd = ["ffmpeg", "-y", "-nostdin", "-ss", str(start_time or 0), "-i", cached_base]
                if end_time is not None:
                    trim_duration = end_time - (start_time or 0)
                    fb_cmd.extend(["-t", str(trim_duration)])
                fb_cmd.extend(["-c:a", codec, "-b:a", "128k", sliced_path])
                fb_rc, _, fb_err = await _run_ffmpeg(fb_cmd)
                slice_ok = fb_rc == 0
            if not slice_ok and os.path.exists(sliced_path):
                os.remove(sliced_path)  # partial output of a failed or timed-out run

            if slice_ok and os.path.exists(sliced_path) and os.path.getsize(sliced_path) > 0:
                tag_info = dict(base_info or {})
                if not tag_info:
                    cached_meta = database.get_cached_info(clean_base)
                    if cached_meta and cached_meta[0]:
                        try:
                            tag_info = json.loads(cached_meta[0])
                        except:
                            pass
                chapters = _get_video_chapters(tag_info)
                ch_idx, chapter = _find_chapter(chapters, start_time, end_time)
                if chapter:
                    orig_title = tag_info.get("title") or "Singles"
                    album_name = tag_info.get("album") or orig_title
                    tag_info["orig_title"] = orig_title
                    tag_info["title"] = chapter["title"]
                    tag_info["track"] = chapter["title"]
                    tag_info["album"] = album_name
                    tag_info["artist"] = tag_info.get("artist") or tag_info.get("uploader") or tag_info.get("channel") or tag_info.get("creator") or "Unknown Artist"
                    tag_info["track_number"] = ch_idx + 1
                    tag_info["total_tracks"] = len(chapters)

                # Process companion LRC for this slice if base LRC exists
                base_lrc_candidates = [
                    os.path.join(CACHE_DIR, f"{_get_cache_id(clean_base)}.lrc"),
                    os.path.join(output_dir, f"{_get_cache_id(clean_base)}.lrc"),
                    os.path.splitext(cached_base)[0] + ".lrc"
                ]
                for c_lrc in base_lrc_candidates:
                    if os.path.exists(c_lrc):
                        try:
                            with open(c_lrc, "r", encoding="utf-8", errors="ignore") as f:
                                base_lrc_content = f.read()
                            sliced_lrc = _slice_lrc(base_lrc_content, start_time or 0, end_time)
                            if sliced_lrc:
                                slice_lrc_path = os.path.join(output_dir, f"{safe_id}.lrc")
                                with open(slice_lrc_path, "w", encoding="utf-8") as f:
                                    f.write(sliced_lrc)
                                _embed_lyrics_in_audio(sliced_path, _extract_clean_lyrics(sliced_lrc))
                                tag_info["lyrics"] = sliced_lrc
                                break
                        except Exception as e:
                            logger.warning(f"Error slicing LRC for {video_id}: {e}")

                _tag_audio_file(sliced_path, tag_info, webpage_url=_make_yt_url(clean_base))
                return sliced_path, tag_info, None
            else:
                err_msg = _clean_ffmpeg_error(fb_err or trim_err)
                logger.warning(f"ffmpeg slicing failed for {video_id} on base {cached_base}: {err_msg}")
                try:
                    os.remove(cached_base)
                    logger.info(f"Purged unsliceable cached base: {cached_base}")
                except Exception:
                    pass
                return None, None, "❌ Failed to trim audio track from base file"
        else:
            return None, None, base_err or "❌ Base audio not available for trimming track"

    if duration <= 600 or for_slicing:
        fmt = "best"
        format_selector = "ba[acodec=opus]/ba[ext=m4a]/ba/b/best"
        pp_args = []
    else:
        fmt = "opus"
        format_selector = None
        pp_args = [
            "--postprocessor-args",
            "ffmpeg:-ac 1 -ar 24000 -b:a 64k"
        ]

    safe_id = _get_cache_id(video_id)
    out_template = os.path.join(output_dir, f"{safe_id}.%(ext)s")
    
    # A base track for slicing may be longer than a sendable one, but not unbounded; every path has a
    # size cap (--max-filesize when the server announces a size, the directory watchdog otherwise).
    if for_slicing:
        max_filter_dur = MAX_BASE_AUDIO_SECONDS
        size_cap_mb, dir_cap = MAX_BASE_AUDIO_MB, MAX_BASE_AUDIO_DIR_BYTES
    else:
        max_filter_dur = max(duration, MAX_DURATION_AUDIO)
        size_cap_mb, dir_cap = MAX_AUDIO_SOURCE_MB, MAX_AUDIO_DIR_BYTES
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--match-filter", f"duration<=?{max_filter_dur}",
        "--max-filesize", f"{size_cap_mb}M",
    ]

    if format_selector:
        cmd.extend(["-f", format_selector])

    cmd.extend([
        "-x",
        "--audio-format", fmt,
        "--embed-metadata",
        "--embed-thumbnail",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs", "en.*,ru.*,orig,-live_chat",
        "--convert-subs", "lrc",
        "--no-abort-on-error",
        "--ignore-errors",
        "--parse-metadata", "%(webpage_url)s:%(meta_comment)s",
        "--parse-metadata", "%(webpage_url)s:%(meta_description)s",
        "--no-warnings",
        "--geo-bypass",
        "--js-runtimes", f"deno:{DENO_PATH}",
        "--no-cache-dir",
        "--no-config",
        "--add-header", "Accept-Language: en-US,en;q=0.9",
        "--print-json",
        "-o", out_template,
    ])
    # yt-dlp's default clients, sections included (see _download_video); mobile clients only as the retry
    cmd.extend(_youtube_extractor_args(video_id, player_client, custom_proxy, use_cookies))
    if pp_args:
        cmd.extend(pp_args)
    
    url = _make_yt_url(video_id)
    active_proxy = _get_active_proxy(url, custom_proxy)

    try:
        returncode, stdout, stderr = await _run_ytdlp(
            cmd, url, active_proxy=active_proxy, use_cookies=use_cookies, timeout=YTDLP_DOWNLOAD_TIMEOUT,
            watch_dir=output_dir, max_dir_bytes=dir_cap)

        if returncode != 0:
            err = stderr.decode(errors='replace').strip()
            _log_attempt_failure("audio", video_id, err)
            if (start_time is not None or end_time is not None) and _section_fallback_error(err):
                clean_base = _get_base_video_id(video_id)
                logger.info(f"Section download failed for {video_id} ({err[:100]}). Falling back to local trim from base audio {clean_base}...")
                cached_base = _find_cached_file(clean_base, "audio")
                base_info = None
                if not cached_base:
                    base_path, base_info, base_err = await _download_audio(
                        clean_base, output_dir, duration,
                        start_time=None, end_time=None,
                        use_cookies=use_cookies, custom_proxy=custom_proxy,
                        player_client=player_client
                    )
                    if base_path and os.path.exists(base_path):
                        cached_base = base_path
                
                if cached_base and os.path.exists(cached_base):
                    ext = os.path.splitext(cached_base)[1].lower()
                    sliced_path = os.path.join(output_dir, f"{safe_id}{ext}")
                    trim_cmd = ["ffmpeg", "-y", "-nostdin"]
                    if start_time is not None:
                        trim_cmd.extend(["-ss", str(start_time)])
                    trim_cmd.extend(["-i", cached_base])
                    if end_time is not None:
                        trim_duration = end_time - (start_time or 0)
                        trim_cmd.extend(["-t", str(trim_duration)])
                    trim_cmd.extend(["-c", "copy", "-map_chapters", "-1", sliced_path])
                    
                    logger.info(f"Trimming section {start_time or 0}-{end_time or 'inf'} locally using ffmpeg: {' '.join(trim_cmd)}")
                    trim_rc, _, _ = await _run_ffmpeg(trim_cmd)
                    if trim_rc == 0 and os.path.exists(sliced_path):
                        tag_info = dict(base_info or {})
                        chapters = _get_video_chapters(tag_info)
                        ch_idx, chapter = _find_chapter(chapters, start_time, end_time)
                        if chapter:
                            tag_info["title"] = chapter["title"]
                            tag_info["track"] = chapter["title"]
                            tag_info["album"] = tag_info.get("album") or tag_info.get("title") or "Singles"
                            tag_info["artist"] = tag_info.get("artist") or tag_info.get("uploader") or tag_info.get("channel") or tag_info.get("creator") or "Unknown Artist"
                            tag_info["track_number"] = ch_idx + 1
                            tag_info["total_tracks"] = len(chapters)
                        _tag_audio_file(sliced_path, tag_info, webpage_url=_make_yt_url(clean_base))
                        return sliced_path, tag_info, None

            if not player_client and _mobile_client_retry_useful(err, start_time, end_time):
                logger.info(f"Received 403/format/ffmpeg issue downloading audio for {video_id}. Retrying with mobile player_client...")
                return await _download_audio(video_id, output_dir, duration, start_time=start_time, end_time=end_time, use_cookies=use_cookies, custom_proxy=custom_proxy, player_client="android,ios,web")

            if "duration" in err.lower() or "filter" in err.lower():
                return None, None, f"⏱ Audio is longer than {MAX_DURATION_AUDIO // 60} minutes"
            
            logger.warning(f"Audio download failed for {video_id}: {err}")
            return None, None, f"yt-dlp error: {_public_error(err)[:200]}"

        if not stdout:
            err = stderr.decode(errors='replace').strip()
            logger.warning(f"yt-dlp audio returned no stdout for {video_id}. Stderr: {err}")
            if "duration" in err.lower():
                return None, None, f"⏱ Audio is longer than {MAX_DURATION_AUDIO // 60} minutes"
            if err:
                return None, None, f"yt-dlp error: {_public_error(err)[:200]}"
            return None, None, "⚠️ Audio was filtered out or restricted"

        info = json.loads(stdout.decode(errors='replace').strip())
        info["_bot_channel"] = _current_channel(active_proxy, use_cookies)  # for the cover art

        filepath = None
        expected_path = os.path.join(output_dir, f"{safe_id}.opus")
        if os.path.exists(expected_path):
            filepath = expected_path
        else:
            json_path = info.get("_filename") or info.get("filename")
            if json_path and _is_inside(json_path, output_dir):
                base = os.path.splitext(json_path)[0]
                for ext in ['.opus', '.mp3', '.m4a', '.webm']:
                    candidate = base + ext
                    if os.path.exists(candidate):
                        filepath = candidate
                        break
            if not filepath:
                filepath = _find_file_in_dir(output_dir, ['.opus', '.mp3', '.m4a', '.webm'], prefix=safe_id)

        if filepath and os.path.exists(filepath) and os.path.getsize(filepath) > 0:
            if not for_slicing:
                # Process and embed lyrics into audio file & generate standardized .lrc
                _process_subtitles_and_lyrics(output_dir, safe_id, filepath, embed_lyrics=True)

                # Resolve chapter if start_time / end_time is specified
                chapters = _get_video_chapters(info)
                ch_idx, chapter = _find_chapter(chapters, start_time, end_time)
                tag_info = dict(info)
                if chapter:
                    tag_info["title"] = chapter["title"]
                    tag_info["track"] = chapter["title"]
                    tag_info["album"] = info.get("album") or info.get("title") or "Singles"
                    tag_info["artist"] = info.get("artist") or info.get("uploader") or info.get("channel") or info.get("creator") or "Unknown Artist"
                    tag_info["track_number"] = ch_idx + 1
                    tag_info["total_tracks"] = len(chapters)

                # Ensure comprehensive tags and cover art are embedded
                _tag_audio_file(filepath, tag_info, webpage_url=_make_yt_url(video_id))
                size = os.path.getsize(filepath)
                if size > MAX_FILESIZE_BYTES:
                    os.remove(filepath)
                    return None, info, f"📦 Audio file exceeds {MAX_FILESIZE_MB} MB"
            else:
                # For slicing, only extract the companion .lrc file without modifying the base audio container with Mutagen
                _process_subtitles_and_lyrics(output_dir, safe_id, filepath, embed_lyrics=False)

            return filepath, info, None
        
        # Check if there is a partial file indicating a size limit abort
        for f in os.listdir(output_dir):
            if f.lower().startswith(safe_id.lower()) and (f.lower().endswith('.part') or f.lower().endswith('.ytdl')):
                return None, info, f"📦 Audio file exceeds {MAX_FILESIZE_MB} MB"
        
        logger.error(f"Audio file not found for {video_id}. Expected: {filepath}. Dir contents: {os.listdir(output_dir)}")
        return None, info, "Download completed but file not found"
    except asyncio.TimeoutError:
        return None, None, "⏱ Download timed out (5 min limit)"
    except DownloadStalled:
        logger.warning(f"Download of {video_id} through a proxy stalled: no data for {PROXY_STALL_SECONDS} s")
        return None, None, f"⏱ Download stalled (no data for {PROXY_STALL_SECONDS} s)"
    except OutputTooLarge:
        logger.warning(f"Audio download of {video_id} printed more than {TOOL_MAX_STDOUT_BYTES} bytes")
        return None, None, TOO_MUCH_DATA_ERROR
    except DirTooLarge:
        logger.warning(f"Audio download of {video_id} killed: more than {dir_cap // (1024 * 1024)} MB on disk")
        return None, None, f"📦 Audio file exceeds {MAX_FILESIZE_MB} MB"
    except SlotBusy:
        return None, None, "The bot is busy right now, please try again in a minute."
    except Exception as e:
        logger.error(f"Error in _download_audio for {video_id}: {e}")
        return None, None, f"Error: {_public_error(e)}"


def _get_navidrome_config() -> tuple[str | None, str | None, str | None, str | None, str | None, str]:
    """Get Navidrome / Subsonic configuration from environment or database."""
    url = os.getenv("NAVIDROME_URL") or os.getenv("SUBSONIC_URL") or database.get_config("navidrome_url")
    user = os.getenv("NAVIDROME_USER") or os.getenv("SUBSONIC_USER") or database.get_config("navidrome_user")
    password = os.getenv("NAVIDROME_PASSWORD") or os.getenv("SUBSONIC_PASSWORD") or database.get_config("navidrome_password")
    token = os.getenv("NAVIDROME_TOKEN") or os.getenv("SUBSONIC_TOKEN") or database.get_config("navidrome_token")
    salt = os.getenv("NAVIDROME_SALT") or os.getenv("SUBSONIC_SALT") or database.get_config("navidrome_salt")
    music_dir = os.getenv("NAVIDROME_MUSIC_DIR") or os.getenv("MUSIC_DIR") or database.get_config("navidrome_music_dir")
    if not music_dir:
        if os.path.exists("/music") and os.path.isdir("/music"):
            music_dir = "/music"
        else:
            music_dir = os.path.join("data", "music")
    return url, user, password, token, salt, music_dir


FILENAME_MAX_BYTES = 200
NAVIDROME_EXISTS = "already in the library"


_library_lock = threading.Lock()


def _copy_new_file(src: str, dest: str, prepare=None) -> bool:
    """Put a copy of src at dest unless dest exists: nothing is overwritten. The copy is made, and
    prepare(path) run on it, under a hidden temporary name and then renamed, so a file under the final
    name is always complete, also after a kill. False if dest was there."""
    if os.path.lexists(dest):
        return False
    # the extension stays: tagging goes by it; the leading dot hides the file from library scans
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".ytms-", suffix=os.path.splitext(dest)[1])
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out, 1024 * 1024)
        shutil.copystat(src, tmp)  # the source's mode: a temporary file starts as 0600
        if prepare:
            prepare(tmp)
        with _library_lock:
            if os.path.lexists(dest):
                return False
            os.replace(tmp, dest)
        return True
    finally:
        try:
            os.unlink(tmp)  # gone already after the rename
        except OSError:
            pass


def _sanitize_filename(name: str, max_length: int = 100) -> str:
    """Sanitize directory and file names for cross-platform compatibility."""
    if not name:
        return "Unknown"
    cleaned = re.sub(r'[\\/*?:"<>|\x00-\x1f]', '_', str(name))
    cleaned = re.sub(r'\s+', ' ', cleaned).strip('. ')
    cleaned = cleaned[:max_length]
    # file systems limit a name to 255 bytes; leave room for a part number and the extension
    while len(cleaned.encode("utf-8", "surrogatepass")) > FILENAME_MAX_BYTES:
        cleaned = cleaned[:-1]
    return cleaned.rstrip('. ') or "Unknown"


def _trigger_subsonic_scan(server_url: str, user: str, password: str = None, token: str = None, salt: str = None) -> tuple[bool, str]:
    """Trigger a library scan on Navidrome / Subsonic server using REST API."""
    if token and salt:
        auth_token = token
        auth_salt = salt
    elif password:
        auth_salt = secrets.token_hex(8)
        auth_token = hashlib.md5((password + auth_salt).encode('utf-8')).hexdigest()
    else:
        return False, "No password or token+salt configured for Navidrome authentication."
    
    base_url = server_url.rstrip('/')
    params = {
        'u': user,
        't': auth_token,
        's': auth_salt,
        'v': '1.17.0',
        'c': 'DeltaChatYTBot',
        'f': 'json'
    }
    query_string = urllib.parse.urlencode(params)
    scan_url = f"{base_url}/rest/startScan.view?{query_string}"
    
    try:
        req = urllib.request.Request(
            scan_url,
            headers={'User-Agent': 'DeltaChatYTBot/1.0'}
        )
        with urllib.request.urlopen(req, timeout=15) as response:
            data = json.loads(response.read(STATUS_PAGE_MAX_BYTES).decode('utf-8'))
            sub_resp = data.get('subsonic-response', {})
            if sub_resp.get('status') == 'ok':
                scan_status = sub_resp.get('scanStatus', {})
                count = scan_status.get('count')
                if count is not None:
                    return True, f"Scan initiated ({count} files indexed)"
                return True, "Scan initiated successfully"
            else:
                err = sub_resp.get('error', {})
                err_msg = err.get('message') or f"Code {err.get('code')}"
                return False, f"Subsonic error: {err_msg}"
    except Exception as e:
        logger.error(f"Error triggering Navidrome scan at {base_url}: {e}")
        return False, f"Connection failed: {e}"


def _sanitize_cookie_text(raw_text: str) -> str:
    """The sanitized form of a Netscape cookie file's text: one magic header, domain_specified flags
    that match the domain, tabs between fields; lines that are not cookies or comments are dropped."""
    raw_lines = raw_text.splitlines(keepends=True)

    cleaned_lines = ["# Netscape HTTP Cookie File\n"]

    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue

        # Skip existing magic headers since we already put one at line 1
        if stripped.startswith("# Netscape HTTP Cookie File") or stripped.startswith("# HTTP Cookie File"):
            continue

        prefix = ""
        cookie_line = line
        if cookie_line.startswith("#HttpOnly_"):
            prefix = "#HttpOnly_"
            cookie_line = cookie_line[len("#HttpOnly_"):]
        elif cookie_line.startswith("#"):
            cleaned_lines.append(line if line.endswith("\n") else line + "\n")
            continue

        parts = cookie_line.rstrip("\r\n").split("\t")
        if len(parts) < 7:
            # Fallback if separated by multiple spaces
            parts = re.split(r'\t+|\s{2,}', cookie_line.rstrip("\r\n"))

        if len(parts) >= 7:
            domain = parts[0]
            initial_dot = domain.startswith(".")
            expected_flag = "TRUE" if initial_dot else "FALSE"
            parts[1] = expected_flag
            cleaned_lines.append(prefix + "\t".join(parts) + "\n")

    return "".join(cleaned_lines)


def _sanitize_cookies_file(cookies_path: str = COOKIES_PATH) -> bool:
    """
    Sanitize and normalize cookies.txt on disk in-place (see _sanitize_cookies_locked), serialised
    by a lock so two threads never rewrite the file at once.
    """
    with _cookie_lock:
        return _sanitize_cookies_locked(cookies_path)


def _sanitize_cookies_locked(cookies_path: str) -> bool:
    """
    Ensures '# Netscape HTTP Cookie File' magic header is present on line 1,
    fixes domain_specified flags to prevent standard library AssertionError (e.g. vk.com\tTRUE -> vk.com\tFALSE),
    and converts irregular whitespace to tabs. Caller holds _cookie_lock.

    The file is only read when it changed since we last left it, and only rewritten when the
    sanitized text differs, through a unique temporary file and an atomic rename (finding M6).
    """
    if not cookies_path or not os.path.exists(cookies_path):
        return False

    try:
        st = os.stat(cookies_path)
        if _cookie_sig.get(cookies_path) == (st.st_mtime_ns, st.st_size):
            return True
        with open(cookies_path, 'r', encoding='utf-8', errors='replace') as f:
            raw_text = f.read()
        new_text = _sanitize_cookie_text(raw_text)
        if new_text != raw_text:
            _atomic_write(cookies_path, new_text)
            st = os.stat(cookies_path)
        _cookie_sig[cookies_path] = (st.st_mtime_ns, st.st_size)
        return True
    except Exception as e:
        logger.warning(f"Failed to sanitize {cookies_path}: {e}")
        return False


def _load_cookiejar(cookies_path: str):
    """Safely load Netscape cookies into MozillaCookieJar, ensuring file is sanitized first."""
    import http.cookiejar
    jar = http.cookiejar.MozillaCookieJar()
    if not cookies_path or not os.path.exists(cookies_path):
        return jar

    _sanitize_cookies_file(cookies_path)

    try:
        jar.load(cookies_path, ignore_discard=True, ignore_expires=True)
    except Exception as e:
        logger.warning(f"Failed to load sanitized cookies from {cookies_path}: {e}")

    return jar


# ── /cookies: merge an uploaded cookies.txt into data/cookies.txt (admin only) ──

COOKIES_UPLOAD_MAX_BYTES = 512 * 1024   # a browser export with a few hundred cookies is well under 100 KB
COOKIES_BACKUPS_KEEP = 3
_GOOGLE_COOKIE_DOMAINS = ("youtube.com", "google.com")


class CookieUploadError(ValueError):
    """The uploaded file cannot be used; the text is safe to show to the admin (no cookie values)."""


def _is_google_cookie_domain(domain: str) -> bool:
    return any(domain == g or domain.endswith("." + g) for g in _GOOGLE_COOKIE_DOMAINS)


def _parse_cookie_text(sanitized: str):
    """Lines of a sanitized cookie file as a list of (key, domain, line): key is (domain, path, name)
    for a cookie and None for a comment. A cookie line needs 7 tab-separated fields, a name and a
    numeric expiry; the others raise ValueError(line number) so the caller can count them."""
    out = []
    for line in sanitized.splitlines():
        st = line.strip()
        if not st:
            continue
        body = st[len("#HttpOnly_"):] if st.startswith("#HttpOnly_") else None
        if body is None:
            if st.startswith("#"):
                out.append((None, None, line))
                continue
            body = line
        parts = body.rstrip("\r\n").split("\t")
        try:
            if len(parts) < 7 or not parts[0].strip() or not parts[5] or not parts[2].startswith("/"):
                raise ValueError
            int(parts[4])
        except ValueError:
            out.append(("bad", None, line))
            continue
        domain = parts[0].lstrip(".").lower()
        out.append(((parts[0].lower(), parts[2], parts[5]), domain, line))
    return out


def merge_cookie_texts(old_text: str, upload_text: str):
    """Merge an uploaded cookie file into the stored one by identity (domain, path, name).

    Every uploaded cookie replaces the stored one with the same identity or is added. For each
    YouTube/Google domain in the upload (a dotted and an undotted spelling are one domain), stored
    cookies of that domain that the upload does not have are removed, so stale session cookies do
    not stay. Cookies of any other domain are left as they are. Returns (new_text, stats) with
    stats[domain] = {"added", "updated", "removed", "kept"} (counts only, never values)."""
    up = _parse_cookie_text(_sanitize_cookie_text(upload_text))
    old = _parse_cookie_text(_sanitize_cookie_text(old_text)) if old_text.strip() else []
    up_cookies = {}
    for key, dom, line in up:
        if key and key != "bad":
            up_cookies[key] = (dom, line)  # a repeated cookie in the upload: the last one wins
    if not up_cookies:
        raise CookieUploadError("no valid cookie lines (7 tab-separated fields: domain, flag, path, secure, expiry, name, value)")
    purge = {dom for dom, _ in up_cookies.values() if _is_google_cookie_domain(dom)}

    stats: dict = {}

    def st(dom):
        return stats.setdefault(dom, {"added": 0, "updated": 0, "removed": 0, "kept": 0})

    lines, seen = [], set()
    for key, dom, line in old:
        if key is None:
            lines.append(line)
        elif key == "bad":
            continue
        elif key in up_cookies:
            if key in seen:
                continue  # the same identity twice in the stored file: one copy stays
            seen.add(key)
            lines.append(up_cookies[key][1])
            st(dom)["updated"] += 1
        elif dom in purge:
            st(dom)["removed"] += 1
        else:
            lines.append(line)
            st(dom)["kept"] += 1
    for key, (dom, line) in up_cookies.items():
        if key not in seen:
            lines.append(line)
            st(dom)["added"] += 1
    header = "# Netscape HTTP Cookie File"
    body = [l for l in lines if not l.strip().startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File"))]
    return "\n".join([header] + body) + "\n", stats


def _prune_cookie_backups(path: str, keep: int = COOKIES_BACKUPS_KEEP) -> None:
    d, base = os.path.split(os.path.abspath(path))
    names = sorted(n for n in os.listdir(d) if n.startswith(base + ".bak-"))
    for n in names[:-keep] if keep else names:
        try:
            os.unlink(os.path.join(d, n))
        except OSError:
            pass


def apply_cookie_upload(upload_raw: bytes, cookies_path: str = None):
    """Validate an uploaded cookies.txt and merge it into the stored file, under the cookie lock:
    timestamped 0600 backup of the old file (the last 3 are kept), then an atomic write that keeps
    the old file's owner and mode 600. Returns the stats of merge_cookie_texts."""
    cookies_path = cookies_path or COOKIES_PATH
    if len(upload_raw) > COOKIES_UPLOAD_MAX_BYTES:
        raise CookieUploadError(f"the file is larger than {COOKIES_UPLOAD_MAX_BYTES // 1024} KB")
    if b"\0" in upload_raw:
        raise CookieUploadError("this is not a text file")
    text = upload_raw.decode("utf-8", errors="replace")
    first = next((l.strip() for l in text.lstrip("\ufeff").splitlines() if l.strip()), "")
    if not (first.startswith("# Netscape HTTP Cookie File") or first.startswith("# HTTP Cookie File")):
        raise CookieUploadError("the first line is not the Netscape header (# Netscape HTTP Cookie File)")
    with _cookie_lock:
        old_text = ""
        if os.path.exists(cookies_path):
            with open(cookies_path, "r", encoding="utf-8", errors="replace") as f:
                old_text = f.read()
        new_text, stats = merge_cookie_texts(old_text, text.lstrip("\ufeff"))
        if old_text:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            bak = f"{cookies_path}.bak-{stamp}"
            n = 1
            while os.path.exists(bak):
                n += 1
                bak = f"{cookies_path}.bak-{stamp}-{n}"
            fd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(old_text)
            try:
                old = os.stat(cookies_path)
                os.chown(bak, old.st_uid, old.st_gid)
            except (OSError, AttributeError):
                pass
        _atomic_write(cookies_path, new_text, keep_owner=True)
        st = os.stat(cookies_path)
        _cookie_sig[cookies_path] = (st.st_mtime_ns, st.st_size)
        _prune_cookie_backups(cookies_path)
    return stats


def _cookie_stats_text(stats: dict) -> str:
    own = {d: s for d, s in stats.items() if s["added"] or s["updated"] or s["removed"]}
    lines = [f"{d}: {s['added']} added, {s['updated']} updated, {s['removed']} removed, {s['kept']} kept"
             for d, s in sorted(own.items())]
    other = sum(s["kept"] for d, s in stats.items() if d not in own)
    others = sorted(d for d, s in stats.items() if d not in own)
    if others:
        lines.append(f"unchanged: {other} cookies of {', '.join(others)}")
    return "\n".join(lines)


STATUS_PAGE_MAX_BYTES = 5 * 1024 * 1024
STATUS_CACHE_SECONDS = 300
_status_cache: dict[str, tuple[float, tuple[bool, str]]] = {}
_status_lock = threading.Lock()
status_checks_run = {"youtube": 0, "yandex": 0, "navidrome": 0, "jellyfin": 0}  # network checks actually made (tests, load numbers)


_status_name_locks: dict[str, threading.Lock] = {}


def _cached_status(name: str, check) -> tuple[bool, str]:
    """Result of a service status check, reused for STATUS_CACHE_SECONDS. These checks do network
    requests with 10 s timeouts, so the admin's /stats and /help must not repeat them every time
    (finding L2). One check per service at a time: callers wait for the running one and reuse it."""
    with _status_lock:
        name_lock = _status_name_locks.setdefault(name, threading.Lock())
    with name_lock:
        hit = _status_cache.get(name)
        if hit and time.monotonic() - hit[0] < STATUS_CACHE_SECONDS:
            return hit[1]
        status_checks_run[name] = status_checks_run.get(name, 0) + 1
        result = check()
        _status_cache[name] = (time.monotonic(), result)
        return result


_CHALLENGE_MAX_BODY = 60_000  # the real homepage is several hundred KB; a challenge page is tiny


def _is_youtube_challenge(final_url: str, html: str) -> bool:
    """A real YouTube verification challenge, not the word "captcha" somewhere in the page: a
    redirect to the consent or /sorry/ pages or to a recaptcha URL, or a small page with a captcha
    form and none of the normal page config (ytcfg). The full homepage mentions captcha in its JS config."""
    try:
        u = urllib.parse.urlsplit(final_url or "")
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    path = u.path.lower()
    if host == "consent.youtube.com" or host.startswith("consent.") and host.endswith(".google.com"):
        return True
    if path.startswith("/sorry/") or path == "/sorry" or "recaptcha" in path:
        return True
    low = html.lower()
    return len(html) < _CHALLENGE_MAX_BODY and "ytcfg" not in low and ("captcha" in low or "recaptcha" in low)


def _check_youtube_status() -> tuple[bool, str]:
    """Check YouTube cookie configuration, authentication, and session status."""
    cookies_path = os.path.join("data", "cookies.txt")
    if not os.path.exists(cookies_path):
        return False, "Guest mode (no cookies.txt configured)"

    cookie_jar = _load_cookiejar(cookies_path)

    # Check for YouTube / Google cookies
    yt_cookies = [c for c in cookie_jar if "youtube.com" in c.domain or "google.com" in c.domain]
    if not yt_cookies:
        return False, "Guest mode (cookies.txt loaded, but contains no YouTube cookies)"

    # Check for login session cookies
    login_cookies = [c for c in yt_cookies if c.name in ("LOGIN_INFO", "SAPISID", "SID", "SSID", "__Secure-1PAPISID", "__Secure-3PAPISID", "__Secure-1PSID", "__Secure-3PSID")]
    if not login_cookies:
        return False, "Guest mode (cookies loaded, but no active login session tokens found)"

    # Same path as a download: the first configuration that sends cookies, through the local filtering proxy.
    cfg = next((c for c in _get_fallback_configs("https://www.youtube.com/") if c["use_cookies"]), None)
    active_proxy = _get_active_proxy("https://www.youtube.com/", cfg["proxy"] if cfg else None)
    try:
        proxy_url = netsafe.local_proxy_url(active_proxy)
    except ValueError as e:
        return False, f"Unusable proxy setting ({e})"
    handlers = [urllib.request.HTTPCookieProcessor(cookie_jar),
                urllib.request.ProxyHandler({'http': proxy_url, 'https': proxy_url})]
    opener = urllib.request.build_opener(*handlers)
    opener.addheaders = [
        ("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"),
        ("Accept-Language", "en-US,en;q=0.9"),
        ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
    ]

    try:
        req = urllib.request.Request("https://www.youtube.com/")
        with opener.open(req, timeout=10) as response:
            html = response.read(STATUS_PAGE_MAX_BYTES).decode('utf-8', errors='replace')
            
            # Check for YouTube bot-block / reload challenge
            if "The page needs to be reloaded" in html:
                return False, 'Session EXPIRED or FLAGGED ("The page needs to be reloaded")'
            
            if _is_youtube_challenge(response.geturl(), html):
                return False, "CAPTCHA / verification challenge required"

            # Check if session is logged in
            is_logged_in = False
            if re.search(r'["\']LOGGED_IN["\']\s*:\s*true', html, re.IGNORECASE):
                is_logged_in = True
            elif re.search(r'ytcfg\.set\(.*["\']LOGGED_IN["\']\s*:\s*true', html, re.DOTALL | re.IGNORECASE):
                is_logged_in = True

            if not is_logged_in and re.search(r'["\']LOGGED_IN["\']\s*:\s*false', html, re.IGNORECASE):
                return False, "Session EXPIRED or INVALID (logged out)"

            # Try to extract account/channel name or handle
            account_name = None
            patterns = [
                r'"accountName"\s*:\s*\{\s*"simpleText"\s*:\s*"([^"]+)"',
                r'"channelHandle"\s*:\s*"(@[^"]+)"',
                r'"avatar"\s*:\s*\{[^}]*"accessibility"\s*:\s*\{\s*"accessibilityData"\s*:\s*\{\s*"label"\s*:\s*"Account profile photo[^"]*for\s+([^"]+)"',
                r'"avatar"\s*:\s*\{[^}]*"accessibility"\s*:\s*\{\s*"accessibilityData"\s*:\s*\{\s*"label"\s*:\s*"([^"]+)"',
                r'"USER_NAME"\s*:\s*"([^"]+)"',
            ]
            for pat in patterns:
                m = re.search(pat, html)
                if m:
                    candidate = m.group(1).strip()
                    if candidate and not candidate.startswith("Account profile"):
                        account_name = candidate
                        break

            if account_name:
                return True, f"Logged in as {account_name}"
            elif is_logged_in:
                return True, "Session ACTIVE (Logged in)"
            else:
                return True, "Cookies loaded (Tokens present)"
    except urllib.error.HTTPError as e:
        if e.code == 403:
            return False, "HTTP 403 Forbidden (Blocked/Rate-limited by YouTube)"
        if e.code == 429:
            return False, "CAPTCHA / verification challenge required (HTTP 429 Too Many Requests)"
        if e.code in (301, 302, 303, 307):
            return False, "Session EXPIRED (Redirected to login)"
        return False, f"HTTP Error {e.code}: {e.reason}"
    except Exception as e:
        return False, f"Connection check failed ({e})"


def _check_yandex_status() -> tuple[bool, str]:
    """Check Yandex Music authentication and Plus subscription status."""
    global _active_yandex_tld

    token = os.getenv("YANDEX_TOKEN")
    if token:
        try:
            client = _yandex_client(token)
            status = client.account_status()
            display_name = getattr(getattr(client, 'me', None), 'account', None)
            name = getattr(display_name, 'display_name', None) or getattr(display_name, 'login', None) or "User"
            if status.plus.has_plus:
                _active_yandex_tld = 'ru'
                return True, f"Plus ACTIVE via YANDEX_TOKEN (Account: {name})"
            else:
                return False, f"Plus INACTIVE via YANDEX_TOKEN (Account: {name})"
        except Exception as e:
            return False, f"Token verification failed ({e})"

    cookies_path = os.path.join("data", "cookies.txt")
    if not os.path.exists(cookies_path):
        return False, "Not configured (guest mode)"

    cookie_jar = _load_cookiejar(cookies_path)

    yandex_cookies = [cookie for cookie in cookie_jar if "yandex" in cookie.domain]
    if not yandex_cookies:
        return False, "Not configured (no Yandex cookies in cookies.txt)"

    # Gather Yandex domains present in cookies
    yandex_tlds = set()
    for cookie in cookie_jar:
        m = re.search(r'\byandex\.(ru|by|kz|uz|com)\b', cookie.domain)
        if m:
            yandex_tlds.add(m.group(1))

    tlds_to_try = list(yandex_tlds) if yandex_tlds else ['ru', 'by', 'kz', 'uz', 'com']

    handlers = [urllib.request.HTTPCookieProcessor(cookie_jar)]
    active_proxy = YANDEX_PROXY or RU_PROXY or PROXY
    if active_proxy:
        handlers.append(urllib.request.ProxyHandler({'http': active_proxy, 'https': active_proxy}))
    opener = urllib.request.build_opener(*handlers)
    opener.addheaders = [
        ("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"),
        ("Referer", "https://music.yandex.ru/"),
        ("X-Requested-With", "XMLHttpRequest")
    ]

    last_err = None
    for tld in tlds_to_try:
        try:
            req = urllib.request.Request(f"https://music.yandex.{tld}/handlers/library.jsx")
            with opener.open(req, timeout=10) as response:
                data = json.loads(response.read(STATUS_PAGE_MAX_BYTES).decode('utf-8'))
                owner = data.get("owner", {})
                login = owner.get("login")
                name = owner.get("name") or login or "User"

                # Check a test track to verify plus/access on this domain
                track_req = urllib.request.Request(f"https://music.yandex.{tld}/handlers/track.jsx?track=150402031:41648883")
                with opener.open(track_req, timeout=10) as tr_response:
                    tr_data = json.loads(tr_response.read(STATUS_PAGE_MAX_BYTES).decode('utf-8'))
                    if "track" in tr_data:
                        _active_yandex_tld = tld
                        return True, f"Plus ACTIVE on music.yandex.{tld} (Account: {name})"
                    else:
                        return False, f"Logged in on music.yandex.{tld} as {name} (Plus INACTIVE)"
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode('utf-8', errors='replace')
                if "captcha" in body.lower() or ("запросы" in body and "автоматические" in body):
                    last_err = f"CAPTCHA blocked on .{tld}"
                    continue
            except Exception:
                pass
            if e.code == 404:
                last_err = f"Session not found on .{tld}"
            else:
                last_err = f"HTTP {e.code} on .{tld}"
        except Exception as e:
            last_err = str(e)

    return False, f"Cookies EXPIRED, INVALID or BLOCKED ({last_err or 'unknown error'})"


def _check_navidrome_status() -> tuple[bool, str]:
    """Check Navidrome connectivity, authentication, and music directory."""
    nav_url, nav_user, nav_password, nav_token, nav_salt, music_dir = _get_navidrome_config()
    has_auth = bool(nav_password or (nav_token and nav_salt))
    if not nav_url or not nav_user or not has_auth:
        return False, "Not configured (set NAVIDROME_URL, NAVIDROME_USER, NAVIDROME_PASSWORD or NAVIDROME_TOKEN+SALT)"

    if nav_token and nav_salt:
        auth_token = nav_token
        auth_salt = nav_salt
    else:
        auth_salt = secrets.token_hex(8)
        auth_token = hashlib.md5((nav_password + auth_salt).encode('utf-8')).hexdigest()

    base_url = nav_url.rstrip('/')
    params = {
        'u': nav_user,
        't': auth_token,
        's': auth_salt,
        'v': '1.17.0',
        'c': 'DeltaChatYTBot',
        'f': 'json'
    }
    ping_url = f"{base_url}/rest/ping.view?{urllib.parse.urlencode(params)}"
    try:
        req = urllib.request.Request(ping_url, headers={'User-Agent': 'DeltaChatYTBot/1.0'})
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read(STATUS_PAGE_MAX_BYTES).decode('utf-8'))
            sub_resp = data.get('subsonic-response', {})
            if sub_resp.get('status') == 'ok':
                server_ver = sub_resp.get('serverVersion') or sub_resp.get('version') or "OK"
                server_type = str(sub_resp.get('type') or 'Navidrome').capitalize()
                dir_exists = os.path.exists(music_dir) and os.path.isdir(music_dir)
                dir_status = "folder OK" if dir_exists else "folder missing"
                return True, f"{server_type} v{server_ver} ({dir_status}: `{music_dir}`)"
            else:
                err = sub_resp.get('error', {})
                return False, f"Subsonic error: {err.get('message', 'Unknown')} (code {err.get('code')})"
    except Exception as e:
        return False, f"Connection failed ({e})"


def _save_to_navidrome(filepath: str, info: dict, music_dir: str, video_id: str = None, total_duration: int = 0) -> tuple[str | None, str | None, str | None]:
    """
    Save downloaded audio file (and companion .lrc file if present) into Navidrome music directory organized as Artist/Album/Title.ext.
    Returns (destination_audio_path, destination_lrc_path, error_message).
    """
    try:
        if not filepath or not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
            return None, None, f"Source file {filepath} is missing or empty"
        chapters = _get_video_chapters(info)
        full_url = _extract_video_id(video_id) if video_id else ""
        start_time, end_time = _parse_time_param(full_url) if full_url else (None, None)
        ch_idx, chapter = _find_chapter(chapters, start_time, end_time)
        if not total_duration:
            # The caller passes the full length; info from a section download may not have it
            try:
                total_duration = int(round(float(info.get("duration") or 0)))
            except (ValueError, TypeError):
                total_duration = 0
        part_idx, audio_parts = (None, []) if chapter else _find_audio_part(total_duration, start_time, end_time)

        dest_prefix = ""
        if part_idx is not None:
            # Parts of one long recording: an album of numbered tracks, so files
            # don't overwrite each other and sort in order
            title, album, artist = _audio_part_names(info, part_idx, len(audio_parts))
            dest_prefix = f"{part_idx + 1:02d} - "
        elif chapter:
            orig_title = info.get("orig_title") or info.get("video_title") or (info.get("title") if info.get("title") != chapter.get("title") else "Singles")
            if info.get("album") and info["album"] != chapter.get("title"):
                album = info["album"]
            else:
                album = orig_title
            title = chapter.get("title") or info.get("track") or orig_title
            artist = info.get("artist") or info.get("uploader") or info.get("channel") or info.get("creator") or "Unknown Artist"
        else:
            artist = (
                info.get("artist")
                or info.get("uploader")
                or info.get("channel")
                or info.get("creator")
                or "Unknown Artist"
            )
            album = info.get("album") or "Singles"
            title = info.get("track") or info.get("title") or "Unknown Track"
        
        artist_clean = _sanitize_filename(artist)
        album_clean = _sanitize_filename(album)
        title_clean = _sanitize_filename(title)
        
        ext = os.path.splitext(filepath)[1].lower()
        if not ext:
            ext = ".opus"
            
        target_dir = os.path.join(music_dir, artist_clean, album_clean)
        os.makedirs(target_dir, exist_ok=True)
        
        # Parts: "03 - Album.opus" (the "/" in "Part 03/10" would become "_" in a filename)
        dest_filename = f"{dest_prefix}{album_clean}{ext}" if dest_prefix else f"{title_clean}{ext}"
        dest_path = os.path.join(target_dir, dest_filename)
        
        # Full chapter metadata for the copy
        tag_info = dict(info)
        tag_info["title"] = title
        tag_info["track"] = title
        tag_info["artist"] = artist
        tag_info["album"] = album
        if part_idx is not None:
            tag_info["track_number"] = part_idx + 1
            tag_info["total_tracks"] = len(audio_parts)
        elif chapter and ch_idx is not None:
            tag_info["track_number"] = ch_idx + 1
            tag_info["total_tracks"] = len(chapters)
        page_url = _make_yt_url(video_id) if video_id else None
        saved = _copy_new_file(filepath, dest_path,
                               prepare=lambda path: _tag_audio_file(path, tag_info, webpage_url=page_url))
        if saved:
            logger.info(f"Saved audio file to Navidrome directory: {dest_path}")
        else:
            logger.info(f"Already in the Navidrome directory, not overwritten: {dest_path}")

        # Check for companion .lrc file (also for a track that was there: an earlier save may have missed it)
        dest_lrc = None
        lrc_src = os.path.splitext(filepath)[0] + ".lrc"
        if not os.path.exists(lrc_src) and video_id:
            candidate = os.path.join(CACHE_DIR, f"{_get_cache_id(video_id)}.lrc")
            if os.path.exists(candidate):
                lrc_src = candidate
        if os.path.exists(lrc_src):
            dest_lrc = os.path.join(target_dir, f"{title_clean}.lrc")
            if _copy_new_file(lrc_src, dest_lrc):
                logger.info(f"Saved companion lyrics file to Navidrome directory: {dest_lrc}")

        return dest_path, dest_lrc, None if saved else NAVIDROME_EXISTS
    except Exception as e:
        logger.error(f"Failed to save audio to Navidrome directory: {e}")
        return None, None, str(e)


def _refuse_video_ref(bot, accid, msg, video_id: str):
    logger.warning(f"Refused a value that is not a video link or ID: {video_id[:100]!r}")
    _react(bot, accid, msg.id, "❌")
    _send(bot, accid, msg.chat_id, "❌ That is not a video link or ID.")


def _run_ytms(bot, accid, msg, video_id: str):
    """Run /ytms in a background thread with its own event loop."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_do_ytms(bot, accid, msg, video_id))
    finally:
        loop.close()


async def _do_ytms(bot, accid, msg, video_id: str):
    """Download audio, tag it, save it into Navidrome library folder, and trigger Subsonic scan."""
    chat_id = msg.chat_id
    req_msg_id = msg.id
    
    # Check Navidrome config
    nav_url, nav_user, nav_password, nav_token, nav_salt, music_dir = _get_navidrome_config()
    has_auth = bool(nav_password or (nav_token and nav_salt))
    if not nav_url or not nav_user or not has_auth:
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, "⚠️ Navidrome is not configured. Please set NAVIDROME_URL, NAVIDROME_USER, and either NAVIDROME_PASSWORD or NAVIDROME_TOKEN+NAVIDROME_SALT in your .env configuration.")
        return

    # 0. Resolve Yandex preview URL if target is a Yandex preview link
    if _is_yandex_preview_url(video_id):
        resolved = _resolve_yandex_preview(video_id)
        if resolved:
            video_id = resolved
        else:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, "❌ Could not extract video link from Yandex preview.")
            return

    if not _is_video_ref(video_id):
        _refuse_video_ref(bot, accid, msg, video_id)
        return

    logger.info(f"Starting _do_ytms for {video_id} in chat {chat_id}")
    
    process_key = f"ytms_{chat_id}_{video_id}"
    with _processing_lock:
        if process_key in _processing:
            return
        _processing.add(process_key)

    try:
        if not _check_disk_space(bot, accid, msg):
            return

        _react(bot, accid, req_msg_id, "⏳")

        # 1. Fetch info
        configs = _get_fallback_configs(video_id)
        info, error, successful_config_index = await _fetch_video_info_with_fallback(video_id)
        if not info:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Could not fetch audio info: {error or 'Unknown error'}")
            return
        
        try:
            duration = int(round(float(info.get("duration") or 0)))
        except (ValueError, TypeError):
            duration = 0
        full_url = _extract_video_id(video_id) or video_id
        start_time, end_time = _parse_time_param(full_url)
        range_error = _time_range_error(start_time, end_time)
        if range_error:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ {range_error}")
            return
        chapters = _get_video_chapters(info)
        ch_idx, chapter = _find_chapter(chapters, start_time, end_time)

        if start_time is not None or end_time is not None:
            effective_duration = (end_time - (start_time or 0)) if end_time else (duration - (start_time or 0))
            if effective_duration > 7200:
                _react(bot, accid, req_msg_id, "❌")
                _send(bot, accid, chat_id, f"❌ Audio duration ({_format_duration(effective_duration)}) exceeds maximum allowed (120 minutes).")
                return
        else:
            effective_duration = duration
            if duration > MAX_DURATION_AUDIO:
                if chapters:
                    s0 = int(round(float(chapters[0]["start_time"])))
                    e0 = int(round(float(chapters[0]["end_time"])))
                    t0 = chapters[0]["title"]
                    clean_base = _get_base_video_id(video_id)
                    if clean_base.startswith("http://") or clean_base.startswith("https://"):
                        short_id = _get_cache_id(clean_base)
                        database.add_url_mapping(short_id, clean_base)
                    else:
                        short_id = clean_base
                    _react(bot, accid, req_msg_id, "ℹ️")
                    _send(bot, accid, chat_id, f"⏱ Total audio duration ({_format_duration(duration)}) exceeds {MAX_DURATION_AUDIO // 60} minutes.\n\nSave individual tracks from tracklist:\n💾 Track 1: {t0} ({_format_time_range(s0, e0)}): /ytms_{short_id}_{s0}_{e0}")
                    return
                audio_parts = _audio_parts(duration)
                if not audio_parts:
                    _react(bot, accid, req_msg_id, "❌")
                    _send(bot, accid, chat_id, f"❌ Audio duration ({_format_duration(duration)}) exceeds maximum allowed ({MAX_DURATION_AUDIO // 60} minutes).")
                    return
                # Save part 1; the reply links the next part
                start_time, end_time = audio_parts[0]
                base_url = _make_yt_url(_get_base_video_id(video_id))
                sep = "&" if "?" in base_url else "?"
                video_id = f"{base_url}{sep}start={start_time}&end={end_time}"
                effective_duration = end_time - start_time

        # 2. Check if already in cache, or download
        cache_path = _find_cached_file(video_id, "audio")
        filepath = cache_path
        
        if not filepath:
            with get_download_lock(video_id + "audio"):
                filepath = _find_cached_file(video_id, "audio")
                if not filepath:
                    last_error = None
                    _begin_request()
                    for idx in range(successful_config_index, len(configs)):
                        cfg = configs[idx]
                        _stat_channel.set(cfg.get("name"))
                        tmpdir = tempfile.mkdtemp(prefix="ytms_")
                        try:
                            start_time, end_time = _parse_time_param(video_id)
                            dl_path, dl_info, dl_err = await _download_audio(
                                video_id, tmpdir, duration,
                                start_time=start_time, end_time=end_time,
                                use_cookies=cfg["use_cookies"], custom_proxy=cfg["proxy"]
                            )
                            if dl_err:
                                last_error = dl_err
                                if dl_err.startswith(BUSY_PREFIX) or _is_video_error(dl_err) or _is_limit_refusal(dl_err):
                                    break
                                continue
                            if dl_path and os.path.exists(dl_path):
                                os.makedirs(CACHE_DIR, exist_ok=True)
                                actual_ext = os.path.splitext(dl_path)[1].lower()
                                safe_cache_id = _get_cache_id(video_id)
                                saved_cache = os.path.join(CACHE_DIR, f"{safe_cache_id}{actual_ext}")
                                shutil.move(dl_path, saved_cache)
                                _trim_cache_size()
                                filepath = saved_cache
                                lrc_candidate = os.path.join(tmpdir, f"{safe_cache_id}.lrc")
                                if os.path.exists(lrc_candidate):
                                    shutil.move(lrc_candidate, os.path.join(CACHE_DIR, f"{safe_cache_id}.lrc"))
                                if dl_info:
                                    info = dl_info
                                break
                        finally:
                            shutil.rmtree(tmpdir, ignore_errors=True)
                            _stat_channel.set(None)
                    if not filepath:
                        if last_error and not last_error.startswith(BUSY_PREFIX) and not _is_limit_refusal(last_error):
                            _note_all_failed(_kind_of_request("audio", *_parse_time_param(video_id)), video_id)
                        _react(bot, accid, req_msg_id, "❌")
                        _send(bot, accid, chat_id, f"❌ {last_error or 'Download failed'}")
                        return

        # 3. Save to Navidrome directory
        _react(bot, accid, req_msg_id, "⌛")
        dest_path, dest_lrc, save_err = _save_to_navidrome(filepath, info, music_dir, video_id=video_id, total_duration=duration)
        existed = save_err == NAVIDROME_EXISTS
        if save_err and not existed:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Failed to save to Navidrome directory: {save_err}")
            return

        # 4. Trigger Subsonic REST library scan (also for a track that was there: its scan may have failed)
        scan_ok, scan_msg = _trigger_subsonic_scan(
            nav_url, nav_user, password=nav_password, token=nav_token, salt=nav_salt
        )

        # 5. Format response message
        part_idx, audio_parts = (None, []) if chapter else _find_audio_part(duration, start_time, end_time)
        if part_idx is not None:
            title, album, artist = _audio_part_names(info, part_idx, len(audio_parts))
        elif chapter:
            title = chapter.get("title") or info.get("track") or info.get("title") or video_id
            album = info.get("album") or info.get("title") or "Singles"
            artist = info.get("artist") or info.get("uploader") or info.get("channel") or info.get("creator") or "Unknown Artist"
        else:
            title = info.get("track") or info.get("title") or video_id
            artist = (
                info.get("artist")
                or info.get("uploader")
                or info.get("channel")
                or info.get("creator")
                or "Unknown Artist"
            )
            album = info.get("album") or "Singles"

        rel_path = os.path.relpath(dest_path, music_dir)
        dur_str = _format_duration(effective_duration) if effective_duration else "?"
        filesize = os.path.getsize(dest_path if existed else filepath)
        size_str = _format_size(filesize)
        ext_str = os.path.splitext(filepath)[1].lower().replace(".", "").upper()
        lyrics_suffix = " + 📝 Lyrics" if dest_lrc else ""
        clean_base = _get_base_video_id(video_id)

        caption = (
            f"{'ℹ️ **Already in the Navidrome library, nothing was overwritten.**' if existed else '💾 **Saved to Navidrome library!**'}\n\n"
            f"🎵 **Title:** {title}\n"
            f"👤 **Artist:** {artist}\n"
            f"💿 **Album:** {album}\n"
            f"📁 **Path:** `{rel_path}` ({dur_str}, {size_str}, {ext_str}{lyrics_suffix})\n"
            f"🔄 **Navidrome Scan:** {scan_msg}\n\n"
            f"🔗 {_make_yt_url(clean_base)}"
        )

        if chapter and ch_idx is not None and ch_idx + 1 < len(chapters):
            next_ch = chapters[ch_idx + 1]
            next_s = int(round(float(next_ch["start_time"])))
            next_e = int(round(float(next_ch["end_time"])))
            next_title = next_ch["title"]
            next_range_str = _format_time_range(next_s, next_e)
            
            if clean_base.startswith("http://") or clean_base.startswith("https://"):
                short_id = _get_cache_id(clean_base)
                database.add_url_mapping(short_id, clean_base)
            else:
                short_id = clean_base
            
            caption += f"\n\n▶️ Next track: {next_title} ({next_range_str}): /ytms_{short_id}_{next_s}_{next_e}"
            caption += f"\n💿 Download audio: /ytm_{short_id}_{next_s}_{next_e}"
        elif part_idx is not None and part_idx + 1 < len(audio_parts):
            next_s, next_e = audio_parts[part_idx + 1]
            if clean_base.startswith("http://") or clean_base.startswith("https://"):
                short_id = _get_cache_id(clean_base)
                database.add_url_mapping(short_id, clean_base)
            else:
                short_id = clean_base
            caption += f"\n\n▶️ Next part {part_idx + 2}/{len(audio_parts)} ({_format_time_range(next_s, next_e)}): /ytms_{short_id}_{next_s}_{next_e}"
            caption += f"\n💿 Download audio: /ytm_{short_id}_{next_s}_{next_e}"

        _send(bot, accid, chat_id, caption)
        _react(bot, accid, req_msg_id, "ℹ️" if existed else "☑️")
        if not existed:
            database.add_download(chat_id, msg.from_id, video_id, title, int(effective_duration or 0), "audio_navidrome", filesize)

    except Exception as e:
        logger.error(f"Error in _do_ytms for {video_id}: {e}", exc_info=True)
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Error saving to Navidrome: {_public_error(e)}")
    finally:
        with _processing_lock:
            _processing.discard(process_key)


def _run_download(bot, accid, msg, video_id: str, download_type: str, edit_preview: bool = False):
    """Run download in a background thread with its own event loop."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_do_download(bot, accid, msg, video_id, download_type, edit_preview))
    finally:
        loop.close()


_anti_spam_warnings: dict[str, float] = {}
_anti_spam_warnings_lock = threading.Lock()


def _warn_anti_spam_once(key: str) -> bool:
    """True if the "already sent recently" notice for this chat/video/type may be sent now
    (at most once per 10 s). The map is pruned by age, so it cannot grow without bound (finding L4)."""
    now = time.time()
    with _anti_spam_warnings_lock:
        if now - _anti_spam_warnings.get(key, 0) <= 10:
            return False
        _anti_spam_warnings[key] = now
        if len(_anti_spam_warnings) > 200:
            for k in [k for k, t in _anti_spam_warnings.items() if now - t > 60]:
                del _anti_spam_warnings[k]
        return True

# ── /yts: save a video into the Jellyfin library ──

def _get_jellyfin_config() -> tuple[str | None, str | None, str]:
    """(url, api_key, media_dir) from the environment or the database. URL and key are optional:
    without them the video is still saved and Jellyfin's own folder watching has to pick it up."""
    url = os.getenv("JELLYFIN_URL") or database.get_config("jellyfin_url")
    api_key = os.getenv("JELLYFIN_API_KEY") or database.get_config("jellyfin_api_key")
    media_dir = os.getenv("JELLYFIN_MEDIA_DIR") or database.get_config("jellyfin_media_dir") or "/jellyfin"
    return url, api_key, media_dir


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the API key must never follow a redirect to another host


def _jellyfin_open(req: urllib.request.Request, timeout: float):
    # No proxy from the environment: Jellyfin is a service of our own network, not the internet.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    return opener.open(req, timeout=timeout)


def _jellyfin_request(url: str, path: str, api_key: str | None, method: str = "GET") -> urllib.request.Request:
    """The one place that builds a Jellyfin API request. Jellyfin 12.x answers 401 to `X-Emby-Token` and
    to `?api_key=` and accepts the key as `Authorization: MediaBrowser Token="<key>"`. The key goes only
    into this header: never into the URL, a log line or a chat message."""
    headers = {"User-Agent": "DeltaChatYTBot/1.0"}
    if api_key:
        headers["Authorization"] = f'MediaBrowser Token="{api_key}"'
    return urllib.request.Request(f"{url.rstrip('/')}{path}", data=b"" if method == "POST" else None,
                                  method=method, headers=headers)


def _trigger_jellyfin_refresh(url: str, api_key: str | None) -> tuple[bool, str]:
    """Ask Jellyfin to scan its libraries (POST /Library/Refresh, answers 204; admin key needed)."""
    if not url:
        return False, "Jellyfin URL is not configured (JELLYFIN_URL)"
    if not api_key:
        return False, "Jellyfin API key is not configured (JELLYFIN_API_KEY)"
    req = _jellyfin_request(url, "/Library/Refresh", api_key, "POST")
    try:
        with _jellyfin_open(req, 15) as resp:
            resp.read(1024)
            if 200 <= resp.status < 300:
                return True, "Library scan started"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (401, 403):
            logger.warning(f"Jellyfin answered HTTP {e.code} to POST /Library/Refresh sent with "
                           f"'Authorization: MediaBrowser Token=\"<key>\"': check JELLYFIN_API_KEY (an admin key)")
            return False, f"Jellyfin rejected the API key (HTTP {e.code})"
        return False, f"Jellyfin answered HTTP {e.code}"
    except Exception as e:
        logger.error(f"Error triggering Jellyfin refresh: {type(e).__name__}")
        return False, f"Connection failed ({type(e).__name__})"


def _check_jellyfin_status() -> tuple[bool, str]:
    """Jellyfin reachable and the API key accepted (GET /System/Info with the key; /System/Info/Public
    when no key is set) plus the free space of the media folder."""
    url, api_key, media_dir = _get_jellyfin_config()
    if not url:
        return False, "Not configured (set JELLYFIN_URL, JELLYFIN_API_KEY, JELLYFIN_MEDIA_DIR)"
    try:
        req = _jellyfin_request(url, "/System/Info" if api_key else "/System/Info/Public", api_key)
        with _jellyfin_open(req, 10) as resp:
            data = json.loads(resp.read(STATUS_PAGE_MAX_BYTES).decode("utf-8"))
        version = data.get("Version") or "OK"
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (401, 403):
            return False, f"API key rejected (HTTP {e.code}): check JELLYFIN_API_KEY"
        return False, f"Connection failed (HTTP {e.code})"
    except Exception as e:
        return False, f"Connection failed ({type(e).__name__})"
    if os.path.isdir(media_dir):
        try:
            free = shutil.disk_usage(media_dir).free
            folder = f"folder OK: `{media_dir}`, {free / 1024 ** 3:.1f} GB free"
        except OSError:
            folder = f"folder unreadable: `{media_dir}`"
    else:
        folder = f"folder missing: `{media_dir}`"
    key = "" if api_key else ", API key not set"
    return True, f"Jellyfin v{version} ({folder}{key})"


def _yts_free_space_error(media_dir: str, extra: int = 0) -> str | None:
    """None if /yts may go on, else the refusal text. Checked before the download (the working space in
    the temp directory too) and again before the file is copied into the library, where `extra` is the
    size about to be written."""
    try:
        free = shutil.disk_usage(media_dir).free
        tmp_free = shutil.disk_usage(tempfile.gettempdir()).free if not extra else None
    except OSError as e:
        logger.error(f"Cannot read free space of {media_dir}: {e}")
        return "❌ Cannot read the free space of the Jellyfin folder."
    if free - extra < YTS_MIN_FREE_BYTES:
        return (f"❌ Not enough free disk space: {free / 1024 ** 3:.1f} GB free, "
                f"/yts needs at least {YTS_MIN_FREE_BYTES / 1024 ** 3:.0f} GB (after the file is saved).")
    if tmp_free is not None and tmp_free < YTS_MAX_DIR_BYTES:
        return (f"❌ Not enough free working space: {tmp_free / 1024 ** 3:.1f} GB free in the temporary "
                f"directory, /yts needs {YTS_MAX_DIR_BYTES / 1024 ** 3:.1f} GB.")
    return None


# Characters XML 1.0 cannot carry (and C0/C1 controls); newline and tab are kept for the plot.
_XML_BAD_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ufffe\uffff\ud800-\udfff]")


def _xml_text(value, limit: int, multiline: bool = False) -> str:
    text = _XML_BAD_RE.sub("", str(value or ""))
    if not multiline:
        text = re.sub(r"\s+", " ", text)
    return text.strip()[:limit]


def _jellyfin_nfo(info: dict, video_id: str) -> str:
    """Kodi/Jellyfin style .nfo: title, plot, aired date, studio (the channel), YouTube id. ElementTree
    escapes the values; control characters are removed first."""
    root = ET.Element("episodedetails")
    ET.SubElement(root, "title").text = _xml_text(info.get("title") or video_id, 300)
    ET.SubElement(root, "plot").text = _xml_text(info.get("description"), 4000, multiline=True)
    upload = str(info.get("upload_date") or "")
    if re.fullmatch(r"[0-9]{8}", upload):
        aired = f"{upload[:4]}-{upload[4:6]}-{upload[6:]}"
        ET.SubElement(root, "aired").text = aired
        ET.SubElement(root, "premiered").text = aired
        ET.SubElement(root, "year").text = upload[:4]
    channel = info.get("channel") or info.get("uploader")
    if channel:
        ET.SubElement(root, "studio").text = _xml_text(channel, 200)
    uid = ET.SubElement(root, "uniqueid", {"type": "youtube", "default": "true"})
    uid.text = _xml_text(info.get("id") or video_id, 64)
    ET.indent(root)
    return '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _yts_layout(info: dict, video_id: str, media_dir: str) -> tuple[str, str]:
    """(directory, file name without extension) for <Channel>/<Year>/<Title> [<id>]. Every component goes
    through _sanitize_filename, and the result is checked to stay inside media_dir."""
    channel = _sanitize_filename(info.get("channel") or info.get("uploader") or "Unknown Channel")
    while len(channel.encode("utf-8")) > 200:
        channel = channel[:-1]
    channel = channel.rstrip(". ") or "Unknown Channel"
    upload = str(info.get("upload_date") or "")
    year = upload[:4] if re.fullmatch(r"[0-9]{8}", upload) else "Unknown"
    vid = _sanitize_filename(re.sub(r"[\[\]]", "", str(info.get("id") or video_id)), 40)
    title = _sanitize_filename(info.get("title") or "Untitled")
    while len(title.encode("utf-8")) > 150:  # file names are limited to 255 bytes, not characters
        title = title[:-1]
    title = title.rstrip(". ") or "Untitled"
    target_dir = os.path.join(media_dir, channel, year)
    root = os.path.realpath(media_dir)
    real = os.path.realpath(target_dir)
    if os.path.commonpath([root, real]) != root or real == root:
        raise ValueError("Refusing to write outside the Jellyfin folder")
    return target_dir, f"{title} [{vid}]"


def _yts_existing(target_dir: str, stem: str) -> str | None:
    """The video already saved for this id in target_dir (any title), or None."""
    m = re.search(r" \[([^\[\]]+)\]$", stem)
    if not m or not os.path.isdir(target_dir):
        return None
    suffix = f" [{m.group(1)}]"
    for name in os.listdir(target_dir):
        base, ext = os.path.splitext(name)
        if ext.lower() in (".mp4", ".mkv", ".webm") and base.endswith(suffix):
            return os.path.join(target_dir, name)
    return None


def _yts_place(src: str, dest: str) -> None:
    """Copy src next to dest under a temporary name, make it world-readable, rename it into place."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".yts-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out, 1024 * 1024)
            os.fchmod(out.fileno(), 0o644)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _yts_write_text(dest: str, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest), prefix=".yts-", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _save_to_jellyfin(src_dir: str, filepath: str, info: dict, media_dir: str, video_id: str) -> tuple[str | None, list[str], str | None]:
    """Put the downloaded video, its .nfo, thumbnail and subtitles into the Jellyfin folder.
    Returns (video_path, extra_file_names, error). A video that is already saved (same id, any title) is
    never overwritten: this is checked again here, against the metadata of the finished download. The
    sidecars go first and the video last, so Jellyfin never sees a video without its metadata; if the
    video cannot be placed the sidecars are removed again. Blocking: run in a thread."""
    written: list[str] = []
    try:
        if not filepath or not os.path.isfile(filepath) or os.path.getsize(filepath) == 0:
            return None, [], "Downloaded file is missing or empty"
        if os.path.getsize(filepath) > YTS_MAX_BYTES:
            return None, [], f"📦 Video exceeds the {_format_size(YTS_MAX_BYTES)} limit"
        target_dir, stem = _yts_layout(info, video_id, media_dir)
        existing = _yts_existing(target_dir, stem)
        if existing:
            return None, [], f"Already in the Jellyfin library, not overwritten: {os.path.relpath(existing, media_dir)}"
        # create the directories one by one so the new ones can be made world-readable whatever the umask
        missing = []
        d = target_dir
        while not os.path.isdir(d) and os.path.realpath(d) != os.path.realpath(media_dir):
            missing.append(d)
            d = os.path.dirname(d)
        for d in reversed(missing):
            try:
                os.mkdir(d)
            except FileExistsError:
                continue
            os.chmod(d, 0o755)

        src_base = os.path.splitext(filepath)[0]
        nfo = os.path.join(target_dir, f"{stem}.nfo")
        _yts_write_text(nfo, _jellyfin_nfo(info, video_id))
        written.append(nfo)
        thumb = src_base + ".jpg"
        if os.path.isfile(thumb) and os.path.getsize(thumb) <= YTS_MAX_THUMB_BYTES:
            out = os.path.join(target_dir, f"{stem}-thumb.jpg")
            _yts_place(thumb, out)
            written.append(out)
        sub_re = re.compile(re.escape(os.path.basename(src_base)) + r"\.([A-Za-z0-9-]{2,15})\.(srt|vtt)$")
        subs = 0
        for name in sorted(os.listdir(src_dir)):
            m = sub_re.fullmatch(name)
            sub_path = os.path.join(src_dir, name)
            if m and subs < YTS_MAX_SUBS and os.path.getsize(sub_path) <= YTS_MAX_SUB_BYTES:
                out = os.path.join(target_dir, f"{stem}.{m.group(1)}.{m.group(2)}")
                _yts_place(sub_path, out)
                written.append(out)
                subs += 1
        dest = os.path.join(target_dir, stem + os.path.splitext(filepath)[1].lower())
        _yts_place(filepath, dest)
        return dest, [os.path.basename(w) for w in written], None
    except Exception as e:
        for w in written:  # no sidecars without their video
            try:
                os.unlink(w)
            except OSError:
                pass
        logger.error(f"Failed to save video to the Jellyfin folder: {e}")
        return None, [], _public_error(e)


def _clean_yts_leftovers(media_dir: str) -> int:
    """Remove .yts-*.part files a crash left in the library (at most <Channel>/<Year>/), without
    following symlinks. Runs once at startup, when no /yts can be running."""
    removed = 0
    try:
        for channel in os.scandir(media_dir):
            if not channel.is_dir(follow_symlinks=False):
                continue
            for year in os.scandir(channel.path):
                if not year.is_dir(follow_symlinks=False):
                    continue
                for f in os.scandir(year.path):
                    if f.name.startswith(".yts-") and f.name.endswith(".part") and f.is_file(follow_symlinks=False):
                        try:
                            os.unlink(f.path)
                            removed += 1
                        except OSError:
                            pass
    except OSError:
        pass
    return removed


def _empty_dir(path: str) -> None:
    for entry in os.scandir(path):
        try:
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)
            else:
                os.unlink(entry.path)
        except OSError:
            pass


# Errors another cookie/proxy configuration cannot fix: stop instead of repeating an hour-long download.
_YTS_TERMINAL_PREFIXES = (BUSY_PREFIX, "⏱", "📦", "⚠️")


async def _download_video_library(video_id: str, output_dir: str, use_cookies: bool = True,
                                  custom_proxy: str = None, player_client: str = None) -> tuple[str | None, dict | None, str | None]:
    """Download one video for /yts: best video up to YTS_MAX_HEIGHT plus best audio, merged to mp4, with
    thumbnail and manual subtitles. Own limits (size, duration, directory watchdog); same slot, proxy
    and cookie handling as the other downloads. Returns (filepath, info, error)."""
    safe_id = _get_cache_id(video_id)
    h = YTS_MAX_HEIGHT
    fmt = f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/bv*[height<={h}]+ba/b[height<={h}]"
    cmd = [
        "yt-dlp", "--no-playlist", "-f", fmt,
        "--match-filter", f"duration<={YTS_MAX_SECONDS} & !is_live",
        "--max-filesize", str(YTS_MAX_BYTES),
        "--merge-output-format", "mp4",
        "--write-thumbnail", "--convert-thumbnails", "jpg",
        "--write-subs", "--sub-langs", "en.*,ru.*", "--convert-subs", "srt",
        "--no-warnings", "--geo-bypass",
        "--js-runtimes", f"deno:{DENO_PATH}",
        "--no-cache-dir", "--no-config",
        "--add-header", "Accept-Language: en-US,en;q=0.9",
        "--print-json",
        "-o", os.path.join(output_dir, f"{safe_id}.%(ext)s"),
    ]
    cmd.extend(_youtube_extractor_args(video_id, player_client, custom_proxy, use_cookies))
    url = _make_yt_url(video_id)
    active_proxy = _get_active_proxy(url, custom_proxy)
    try:
        returncode, stdout, stderr = await _run_ytdlp(
            cmd, url, active_proxy=active_proxy, use_cookies=use_cookies, timeout=YTS_DOWNLOAD_TIMEOUT,
            watch_dir=output_dir, max_dir_bytes=YTS_MAX_DIR_BYTES, long_transfer=True)
        err = stderr.decode(errors="replace").strip()
        low = err.lower()
        if returncode != 0:
            if not player_client and ("403" in err or "forbidden" in low or "ffmpeg exited with code" in low or "requested format is not available" in low):
                logger.info(f"403/format issue saving {video_id}; retrying with the mobile player client")
                _empty_dir(output_dir)  # the retry gets a clean directory and a fresh watchdog baseline
                return await _download_video_library(video_id, output_dir, use_cookies, custom_proxy, player_client="android,ios,web")
            logger.warning(f"Library download failed for {video_id}: {err}")
            return None, None, f"yt-dlp error: {_public_error(err)[:200]}"
        if not stdout:
            if "filesize" in low:
                return None, None, f"📦 Video exceeds the {_format_size(YTS_MAX_BYTES)} limit"
            if "duration" in low or "filter" in low or "live" in low:
                return None, None, f"⏱ Video is longer than {YTS_MAX_SECONDS // 60} minutes or is a live stream"
            return None, None, "⚠️ Video was filtered out (possibly too large or restricted)"
        info = json.loads(stdout)
        for ext in (".mp4", ".mkv", ".webm"):
            path = os.path.join(output_dir, safe_id + ext)
            if os.path.isfile(path):
                return path, info, None
        return None, info, "Download completed but file not found"
    except asyncio.TimeoutError:
        return None, None, f"⏱ Download timed out ({YTS_DOWNLOAD_TIMEOUT // 60} min limit)"
    except DirTooLarge:
        logger.warning(f"Library download of {video_id} killed: more than {YTS_MAX_DIR_BYTES // (1024 * 1024)} MB on disk")
        return None, None, f"📦 Video exceeds the {_format_size(YTS_MAX_BYTES)} limit"
    except SlotBusy:
        return None, None, "The bot is busy right now, please try again in a minute."
    except Exception as e:
        logger.error(f"Error in _download_video_library for {video_id}: {e}")
        return None, None, f"Error: {_public_error(e)}"


def _run_yts(bot, accid, msg, video_id: str):
    """Run /yts in a background thread with its own event loop."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_do_yts(bot, accid, msg, video_id))
    finally:
        loop.close()


async def _do_yts(bot, accid, msg, video_id: str):
    """Download a video (up to YTS_MAX_HEIGHT), save it with .nfo, thumbnail and subtitles into the
    Jellyfin folder, and ask Jellyfin to scan. One yt-dlp+ffmpeg job per command; no timers."""
    chat_id = msg.chat_id
    req_msg_id = msg.id
    loop = asyncio.get_running_loop()
    jf_url, jf_key, media_dir = _get_jellyfin_config()
    if not os.path.isdir(media_dir):
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"⚠️ The Jellyfin folder `{media_dir}` does not exist in the bot. Mount it and set JELLYFIN_MEDIA_DIR (see README).")
        return

    if not _is_video_ref(video_id):
        _refuse_video_ref(bot, accid, msg, video_id)
        return

    note = ""
    start_time, end_time = _parse_time_param(video_id)
    if start_time is not None or end_time is not None:
        video_id = _get_base_video_id(video_id)
        note = "ℹ️ /yts saves the whole video; the time range was ignored.\n"

    # one key per video for the whole bot (the library is shared), whatever the URL form or chat
    process_key = f"yts_{_get_base_video_id(video_id)}"
    with _processing_lock:
        if process_key in _processing:
            _send(bot, accid, chat_id, "ℹ️ This video is already being saved.")
            return
        _processing.add(process_key)
    got_run_lock = _yts_run_lock.acquire(blocking=False)
    if not got_run_lock:
        with _processing_lock:
            _processing.discard(process_key)
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, "⏳ Another /yts is still running. Send this one again when it has finished.")
        return

    try:
        if not _check_disk_space(bot, accid, msg):
            return
        refusal = await loop.run_in_executor(None, _yts_free_space_error, media_dir)
        if refusal:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, refusal)
            return

        _react(bot, accid, req_msg_id, "⏳")
        configs = _get_fallback_configs(video_id)
        info, error, first_cfg = await _fetch_video_info_with_fallback(video_id)
        if not info:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Could not fetch video info: {error or 'Unknown error'}")
            return
        try:
            duration = int(round(float(info.get("duration") or 0)))
        except (ValueError, TypeError):
            duration = 0
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, "❌ Live streams cannot be saved.")
            return
        if duration <= 0:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, "❌ The video has no known duration, so the /yts limit cannot be checked.")
            return
        if duration > YTS_MAX_SECONDS:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"⏱ Video duration ({_format_duration(duration)}) exceeds the /yts limit of {YTS_MAX_SECONDS // 60} minutes.")
            return

        title = info.get("title") or video_id
        target_dir, stem = _yts_layout(info, video_id, media_dir)
        existing = await loop.run_in_executor(None, _yts_existing, target_dir, stem)
        if existing:
            _react(bot, accid, req_msg_id, "ℹ️")
            _send(bot, accid, chat_id, f"{note}ℹ️ Already in the Jellyfin library, skipped (nothing is overwritten):\n`{os.path.relpath(existing, media_dir)}`")
            return

        _send(bot, accid, chat_id, f"{note}⬇️ Saving to Jellyfin: {title} ({_format_duration(duration) if duration else '?'}, up to {YTS_MAX_HEIGHT}p). This can take a few minutes.")

        dest = None
        extras: list[str] = []
        last_error = None
        dl_failed = False
        with get_download_lock(video_id + "yts"):
            _begin_request()
            for idx in range(first_cfg, len(configs)):
                cfg = configs[idx]
                _stat_channel.set(cfg.get("name"))
                tmpdir = tempfile.mkdtemp(prefix="yts_")
                try:
                    dl_path, dl_info, dl_err = await _download_video_library(
                        video_id, tmpdir, use_cookies=cfg["use_cookies"], custom_proxy=cfg["proxy"])
                    if dl_err:
                        last_error = dl_err
                        dl_failed = True
                        if dl_err.startswith(_YTS_TERMINAL_PREFIXES) or _is_video_error(dl_err):
                            break
                        continue
                    dl_failed = False
                    if dl_info:
                        info = dl_info
                    refusal = await loop.run_in_executor(
                        None, _yts_free_space_error, media_dir, os.path.getsize(dl_path))
                    if refusal:
                        last_error = refusal.lstrip("❌ ")
                        break
                    _react(bot, accid, req_msg_id, "⌛")
                    dest, extras, save_err = await loop.run_in_executor(
                        None, _save_to_jellyfin, tmpdir, dl_path, info, media_dir, video_id)
                    if save_err:
                        last_error = save_err
                        dest = None
                    break
                finally:
                    shutil.rmtree(tmpdir, ignore_errors=True)
                    _stat_channel.set(None)
        if not dest:
            if dl_failed:
                _note_all_failed("video", video_id)
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ {last_error or 'Download failed'}")
            return

        filesize = os.path.getsize(dest)
        scan_ok, scan_msg = await loop.run_in_executor(None, _trigger_jellyfin_refresh, jf_url, jf_key)
        if scan_ok:
            scan_line = f"🔄 **Jellyfin scan:** {scan_msg}"
        else:
            scan_line = (f"⚠️ **The file is saved, but the Jellyfin scan failed:** {scan_msg}. "
                         f"Jellyfin's own folder watching may still pick it up; otherwise run a library scan by hand.")
        _send(bot, accid, chat_id,
              f"{note}💾 **Saved to Jellyfin library!**\n\n"
              f"🎬 **Title:** {title}\n"
              f"👤 **Channel:** {info.get('channel') or info.get('uploader') or 'Unknown'}\n"
              f"📁 **Path:** `{os.path.relpath(dest, media_dir)}` ({_format_duration(duration) if duration else '?'}, {_format_size(filesize)}"
              f"{', ' + str(len(extras)) + ' extra files' if extras else ''})\n"
              f"{scan_line}\n\n"
              f"🔗 {_make_yt_url(_get_base_video_id(video_id))}")
        _react(bot, accid, req_msg_id, "☑️")
        database.add_download(chat_id, msg.from_id, video_id, title, duration, "video_jellyfin", filesize)
    except Exception as e:
        logger.error(f"Error in _do_yts for {video_id}: {e}", exc_info=True)
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Error saving to Jellyfin: {_public_error(e)}")
    finally:
        _yts_run_lock.release()
        with _processing_lock:
            _processing.discard(process_key)


def _check_disk_space(bot, accid, msg) -> bool:
    """Returns True if there is enough space, False if blocked. Warns admin if low."""
    usage = shutil.disk_usage(CACHE_DIR)
    free_ratio = usage.free / usage.total
    
    if free_ratio < 0.10:
        _react(bot, accid, msg.id, "❌")
        _send(bot, accid, msg.chat_id, "❌ Download unavailable: server is out of disk space.")
        return False
        
    if free_ratio < 0.20:
        last_warn = getattr(_check_disk_space, "last_warn", 0)
        if time.time() - last_warn > 3600:
            _check_disk_space.last_warn = time.time()
            admin_contact = admin_key_contact_id(bot, accid)
            if admin_contact:
                try:
                    admin_chat = bot.rpc.create_chat_by_contact_id(accid, admin_contact)
                    _send(bot, accid, admin_chat, f"⚠️ SYSTEM WARNING: Disk space is below 20%! Only {usage.free // (1024**3)} GB left.")
                except Exception as e:
                    bot.logger.error(f"Failed to warn admin about disk space: {e}")
    return True


_processing = set()
_processing_lock = threading.Lock()

async def _do_download(bot, accid, msg, video_id: str, download_type: str, edit_preview: bool = False):
    """Actual download + send logic. `edit_preview`: `msg` is a preview message the user reacted to;
    after the file is sent the preview is edited to say so (see _mark_preview_sent)."""
    chat_id = msg.chat_id
    req_msg_id = msg.id

    # 0. Resolve Yandex preview URL if target is a Yandex preview link
    if _is_yandex_preview_url(video_id):
        resolved = _resolve_yandex_preview(video_id)
        if resolved:
            video_id = resolved
        else:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, "❌ Could not extract video link from Yandex preview.")
            return

    if not _is_video_ref(video_id):
        _refuse_video_ref(bot, accid, msg, video_id)
        return

    # 0.5. If it's an audio-only platform, force audio download type
    if download_type == "video" and AUDIO_ONLY_URL_RE.search(video_id):
        download_type = "audio"

    if video_id.startswith(("http://", "https://")) and not is_safe_url(video_id):
        logger.warning(f"Blocked unsafe/internal URL in _do_download: {video_id}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, "❌ Cannot download internal, local, or private network targets.")
        return

    logger.info(f"Starting _do_download for {video_id} (type={download_type}) in chat {chat_id}")
    
    process_key = f"{chat_id}_{video_id}_{download_type}"
    with _processing_lock:
        if process_key in _processing:
            # Silently debounce duplicate concurrent requests
            return
        _processing.add(process_key)
        
    try:
        # 1. Anti-spam check (per chat)
        last_sent = database.get_last_download(chat_id, video_id, download_type)
        if time.time() - last_sent < ANTI_SPAM_SECONDS:
            _react(bot, accid, req_msg_id, "ℹ️")
            
            if _warn_anti_spam_once(f"{chat_id}_{video_id}_{download_type}"):
                _send(bot, accid, chat_id, "ℹ️ This video was already sent to this chat recently. Scroll up! 👆")
            return


        # 1.5 Disk space check
        if not _check_disk_space(bot, accid, msg):
            return
    
        # 2. Check cache first
        cache_path = _find_cached_file(video_id, download_type)
        if cache_path:
            os.utime(cache_path, None)
            await _send_from_cache(bot, accid, msg, video_id, download_type, cache_path, None, edit_preview)
            return
    
        # 3. Fetch info to know duration for audio strategy
        configs = _get_fallback_configs(video_id)
        info, error, successful_config_index = await _fetch_video_info_with_fallback(video_id)

        if not info:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Could not fetch video info: {error or 'Unknown error'}")
            return
        
        try:
            duration = int(round(float(info.get("duration") or 0)))
        except (ValueError, TypeError):
            duration = 0
    
        # 4. Wait for lock if already downloading same ID
        with get_download_lock(video_id + download_type):
            cache_path = _find_cached_file(video_id, download_type)
            if cache_path:
                # Re-check anti-spam inside the lock for the current chat
                # This prevents duplicate sends if the user double-tapped the download link
                last_sent_after_lock = database.get_last_download(chat_id, video_id, download_type)
                if time.time() - last_sent_after_lock < ANTI_SPAM_SECONDS:
                    if _warn_anti_spam_once(f"{chat_id}_{video_id}_{download_type}"):
                        _send(bot, accid, chat_id, "ℹ️ This video was already sent to this chat recently. Scroll up! 👆")
                    return
    
                await _send_from_cache(bot, accid, msg, video_id, download_type, cache_path, info, edit_preview)
                return
    
            # ⏳ React: downloading
            _react(bot, accid, req_msg_id, "⏳")
    
            last_error = None
            _begin_request()
            for idx in range(successful_config_index, len(configs)):
                cfg = configs[idx]
                _stat_channel.set(cfg.get("name"))
                tmpdir = tempfile.mkdtemp(prefix="ytbot_")
                try:
                    start_time, end_time = _parse_time_param(video_id)
                    if start_time and start_time > 7200:
                        _react(bot, accid, req_msg_id, "❌")
                        _send(bot, accid, chat_id, "❌ Start time parameter is too large (maximum is 2 hours)")
                        shutil.rmtree(tmpdir, ignore_errors=True)
                        return
                    if end_time and end_time > 7200:
                        _react(bot, accid, req_msg_id, "❌")
                        _send(bot, accid, chat_id, "❌ End time parameter is too large (maximum is 2 hours)")
                        shutil.rmtree(tmpdir, ignore_errors=True)
                        return
                    range_error = _time_range_error(start_time, end_time)
                    if range_error:
                        _react(bot, accid, req_msg_id, "❌")
                        _send(bot, accid, chat_id, f"❌ {range_error}")
                        shutil.rmtree(tmpdir, ignore_errors=True)
                        return

                    if start_time:
                        if end_time:
                            effective_duration = max(0, end_time - start_time)
                        else:
                            effective_duration = max(0, duration - start_time)
                    elif end_time:
                        effective_duration = max(0, end_time)
                    else:
                        effective_duration = duration

                    if download_type == "video":
                        initial_height = 360 if effective_duration > 600 else 480
                        heights_to_try = [480, 360, 240, 144] if initial_height == 480 else [360, 240, 144]
                        is_youtube = (info or {}).get("extractor", "").lower() == "youtube" or bool(YT_URL_RE.search(video_id) or YT_ID_RE.search(video_id))
                        if not is_youtube:
                            heights_to_try = [480]

                        filepath = None
                        info_dl = None
                        error = None
                        for h in heights_to_try:
                            filepath, info_dl, error = await _download_video(
                                video_id, tmpdir, max_height=h, 
                                start_time=start_time, end_time=end_time, 
                                use_cookies=cfg["use_cookies"], custom_proxy=cfg["proxy"]
                            )
                            if filepath and os.path.exists(filepath):
                                if info_dl:
                                    info = info_dl
                                break
                            
                            is_size_or_format_err = error and not _is_video_error(error) and any(term in error.lower() for term in [f"{MAX_FILESIZE_MB} mb", "30 mb", "filtered", "not available", "format"])
                            if is_size_or_format_err and is_youtube:
                                logger.info(f"Retrying {video_id} with lower resolution than {h}p because of size/format limit ({error})...")
                                continue
                            else:
                                break
                        
                        if error and not _is_video_error(error) and any(term in error.lower() for term in [f"{MAX_FILESIZE_MB} mb", "30 mb", "filtered", "not available", "format"]):
                            clean_base = _get_base_video_id(video_id)
                            if clean_base.startswith("http://") or clean_base.startswith("https://"):
                                short_id = _get_cache_id(clean_base)
                                database.add_url_mapping(short_id, clean_base)
                            else:
                                short_id = clean_base
                            error = f"📦 Video exceeds {MAX_FILESIZE_MB} MB size limit even at lower resolutions."
                            sec_s = start_time or 0
                            sec_e = end_time or duration
                            if sec_e and sec_e - sec_s >= 60:
                                # Halves of the requested section: each is about half the size.
                                mid = sec_s + (sec_e - sec_s) // 2
                                error += (
                                    f"\n\nTry it in two halves:"
                                    f"\n📼 {_format_time_range(sec_s, mid)}: /yt_{short_id}_{sec_s}_{mid}"
                                    f"\n📼 {_format_time_range(mid, sec_e)}: /yt_{short_id}_{mid}_{sec_e}"
                                )
                            if start_time is not None or end_time is not None:
                                error += f"\n\nOr audio only: /ytm_{short_id}_{sec_s}_{sec_e}"
                            else:
                                error += f"\n\nOr audio only: /ytm_{short_id}"
                    else:
                        filepath, info_dl, error = await _download_audio(
                            video_id, tmpdir, duration, 
                            start_time=start_time, end_time=end_time, 
                            use_cookies=cfg["use_cookies"], custom_proxy=cfg["proxy"]
                        )
                        if filepath and os.path.exists(filepath) and info_dl:
                            info = info_dl
    
                    if error:
                        last_error = error
                        logger.info(f"Download attempt using {cfg['desc']} failed for {video_id}: {error}.")
                        if error.startswith(BUSY_PREFIX):
                            _react(bot, accid, req_msg_id, "❌")
                            _send(bot, accid, chat_id, f"❌ {error}")
                            return
                        if _is_video_error(error):  # about the video itself: the other channels would say the same
                            _react(bot, accid, req_msg_id, "❌")
                            _send(bot, accid, chat_id, f"❌ {error}")
                            return
                        if _is_limit_refusal(error):
                            _react(bot, accid, req_msg_id, "❌")
                            _send(bot, accid, chat_id, f"❌ {error}")
                            return
                        if idx < len(configs) - 1:
                            logger.info("Retrying with next configuration...")
                            continue
                        _note_all_failed(_kind_of_request(download_type, start_time, end_time), video_id)
                        _react(bot, accid, req_msg_id, "❌")
                        _send(bot, accid, chat_id, f"❌ {error}")
                        return
    
                    if not filepath or not os.path.exists(filepath):
                        last_error = "Download failed: file not found"
                        logger.info(f"Download file check using {cfg['desc']} failed for {video_id}.")
                        if idx < len(configs) - 1:
                            logger.info("Retrying with next configuration...")
                            continue
                        _note_all_failed(_kind_of_request(download_type, start_time, end_time), video_id)
                        _react(bot, accid, req_msg_id, "❌")
                        _send(bot, accid, chat_id, f"❌ {last_error}")
                        return
    
                    os.makedirs(CACHE_DIR, exist_ok=True)
                    actual_ext = os.path.splitext(filepath)[1].lower()
                    safe_cache_id = _get_cache_id(video_id)
                    cache_path = os.path.join(CACHE_DIR, f"{safe_cache_id}{actual_ext}")
                    shutil.move(filepath, cache_path)
                    _trim_cache_size()

                    lrc_candidate = os.path.join(tmpdir, f"{safe_cache_id}.lrc")
                    if os.path.exists(lrc_candidate):
                        shutil.move(lrc_candidate, os.path.join(CACHE_DIR, f"{safe_cache_id}.lrc"))
                    
                    await _send_from_cache(bot, accid, msg, video_id, download_type, cache_path, info, edit_preview)
                    return
    
                finally:
                    shutil.rmtree(tmpdir, ignore_errors=True)
                    _stat_channel.set(None)
    
            _note_all_failed(_kind_of_request(download_type, *_parse_time_param(video_id)), video_id)
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ {last_error or 'Download failed after retry'}")
            
    finally:
        with _processing_lock:
            _processing.discard(process_key)


async def _send_from_cache(bot, accid, msg, video_id, download_type, filepath, info=None, edit_preview: bool = False):
    """Send a file from the cache to the chat."""
    chat_id = msg.chat_id
    req_msg_id = msg.id
    
    _react(bot, accid, req_msg_id, "⌛")

    if not info:
        info, _, _ = await _fetch_video_info_with_fallback(video_id, count_failure=False)

    title = (info or {}).get("title", video_id)
    try:
        total_duration = int(round(float((info or {}).get("duration") or 0)))
    except (ValueError, TypeError):
        total_duration = 0
    duration = total_duration
    full_url = _extract_video_id(video_id) or video_id
    start_time, end_time = _parse_time_param(full_url)
    chapters = _get_video_chapters(info) if info else []
    ch_idx, chapter = _find_chapter(chapters, start_time, end_time)

    if duration:
        if start_time is not None:
            if end_time is not None:
                duration = max(0, end_time - start_time)
            else:
                duration = max(0, duration - start_time)
        elif end_time is not None:
            duration = max(0, end_time)
    filesize = os.path.getsize(filepath)
    dur_str = _format_duration(duration) if duration else "?"
    size_str = _format_size(filesize)

    ext = os.path.splitext(filepath)[1].lower().replace(".", "").upper()
    clean_base = _get_base_video_id(video_id)
    if clean_base.startswith("http://") or clean_base.startswith("https://"):
        short_id = _get_cache_id(clean_base)
        database.add_url_mapping(short_id, clean_base)
    else:
        short_id = clean_base

    is_admin = _is_dc_admin(bot, accid, msg.from_id)
    # save buttons: the admin in a private 1:1 chat only
    save_ok = is_admin and _is_private_chat(bot, accid, chat_id)

    if download_type == "video":
        chunk_s = start_time or 0
        chunk_e = end_time if end_time else (chunk_s + int(duration or 0))
        
        range_suffix = ""
        if start_time is not None or end_time is not None:
            range_str = _format_time_range(chunk_s, chunk_e)
            range_suffix = f" [{range_str}]"
            
        if chapter:
            track_num = ch_idx + 1
            parts = _split_range(*_chapter_bounds(chapter))
            part_idx = _find_video_part(parts, start_time, end_time)
            part_suffix = f", part {part_idx + 1}/{len(parts)}" if part_idx is not None else ""
            caption = f"📺 {title} - Track {track_num}. {chapter['title']}{part_suffix}{range_suffix} ({dur_str}, {size_str}, {ext})\n\n🔗 {_make_yt_url(clean_base)}"
        else:
            caption = f"📺 {title}{range_suffix} ({dur_str}, {size_str}, {ext})\n\n🔗 {_make_yt_url(clean_base)}"
        
        # Check if there is a next part, track or chunk to offer
        next_section = _next_video_section(chapters, ch_idx, start_time, end_time) if chapter else None
        if next_section:
            kind, next_title, next_s, next_e = next_section
            next_range_str = _format_time_range(next_s, next_e)
            next_cmd = f"/yt_{short_id}_{next_s}_{next_e}"
            caption += f"\n\n▶️ Next {kind}: {next_title} ({next_range_str}): {next_cmd}"
        elif (start_time is not None or end_time is not None) and total_duration and total_duration > chunk_e:
            next_s = int(chunk_e)
            next_e = int(min(total_duration, next_s + 600))
            next_range_str = _format_time_range(next_s, next_e)
            next_cmd = f"/yt_{short_id}_{next_s}_{next_e}"
            caption += f"\n\n▶️ Next chunk ({next_range_str}): {next_cmd}"
    else:
        if chapter:
            range_str = _format_time_range(start_time or 0, end_time or int(duration or 0))
            caption = f"🎵 {chapter['title']} [{range_str}] ({dur_str}, {size_str}, {ext})\n\n🔗 {_make_yt_url(clean_base)}"
            if ch_idx is not None and ch_idx + 1 < len(chapters):
                next_ch = chapters[ch_idx + 1]
                next_s = int(round(float(next_ch["start_time"])))
                next_e = int(round(float(next_ch["end_time"])))
                next_title = next_ch["title"]
                next_range_str = _format_time_range(next_s, next_e)
                next_cmd = f"/ytm_{short_id}_{next_s}_{next_e}"
                caption += f"\n\n▶️ Next track: {next_title} ({next_range_str}): {next_cmd}"
                if save_ok:
                    nav_cmd = f"/ytms_{short_id}_{next_s}_{next_e}"
                    caption += f"\n💿💾 Save to Navidrome {nav_cmd}"
        else:
            part_idx, audio_parts = _find_audio_part(total_duration, start_time, end_time)
            if part_idx is not None:
                a_s, a_e = audio_parts[part_idx]
                caption = f"🎵 {title} - Part {part_idx + 1}/{len(audio_parts)} [{_format_time_range(a_s, a_e)}] ({dur_str}, {size_str}, {ext})\n\n🔗 {_make_yt_url(clean_base)}"
                if part_idx + 1 < len(audio_parts):
                    next_s, next_e = audio_parts[part_idx + 1]
                    caption += f"\n\n▶️ Next part {part_idx + 2}/{len(audio_parts)} ({_format_time_range(next_s, next_e)}): /ytm_{short_id}_{next_s}_{next_e}"
                    if save_ok:
                        caption += f"\n💿💾 Save to Navidrome /ytms_{short_id}_{next_s}_{next_e}"
            else:
                caption = f"🎵 {title} ({dur_str}, {size_str}, {ext})\n\n🔗 {_make_yt_url(clean_base)}"
            if part_idx is None and (start_time is not None or end_time is not None) and total_duration:
                chunk_e = end_time if end_time else (start_time or 0) + int(duration or 0)
                if total_duration > chunk_e:
                    next_s = int(chunk_e)
                    next_e = int(min(total_duration, next_s + 600))
                    next_range_str = _format_time_range(next_s, next_e)
                    next_cmd = f"/ytm_{short_id}_{next_s}_{next_e}"
                    caption += f"\n\n▶️ Next chunk ({next_range_str}): {next_cmd}"
                    if save_ok:
                        nav_cmd = f"/ytms_{short_id}_{next_s}_{next_e}"
                        caption += f"\n💿💾 Save to Navidrome {nav_cmd}"

    if edit_preview:
        # Core cannot swap the attachment of a sent message, so the file is a reply to the preview
        # and the preview's own text is edited afterwards.
        sent_id = _send(bot, accid, chat_id, caption, file=filepath, quoted_message_id=req_msg_id)
        if sent_id is not None:
            _mark_preview_sent(bot, accid, req_msg_id, download_type)
    else:
        _send(bot, accid, chat_id, caption, file=filepath)

    logger.info(f"Successfully sent {download_type} '{title}' (duration={dur_str}, size={size_str}, format={ext}) to chat {chat_id}")

    _react(bot, accid, req_msg_id, "☑️")

    database.add_download(chat_id, msg.from_id, video_id, title, int(duration or 0), download_type, filesize)


def _handle_download_command(bot, accid, event, download_type: str, payload: str):
    """Common handler for /yt and /ytm commands."""
    msg = event.msg
    
    logger.info(f"Received download command /{download_type == 'video' and 'yt' or 'ytm'} (payload='{payload}') in chat {msg.chat_id} from {msg.from_id}")
    
    if _is_duplicate_msg(msg.id, "cmd"):
        return
        
    video_id = None
    
    # 1. Try to extract from stripped payload (removing /yt or /ytm command prefix)
    cmd_prefix = "/ytm" if download_type == "audio" else "/yt"
    stripped_payload = payload
    if payload.startswith(cmd_prefix):
        stripped_payload = payload[len(cmd_prefix):]
        if stripped_payload.startswith("_"):
            stripped_payload = stripped_payload[1:]
        stripped_payload = stripped_payload.strip()
        
    if stripped_payload:
        video_id = _extract_video_id(stripped_payload)
        
    # 2. Check quote reply if no video ID was found in the direct payload
    if not video_id:
        quote = getattr(msg, "quote", None) or (msg.get("quote") if isinstance(msg, dict) else None)
        if quote:
            quoted_text = ""
            if isinstance(quote, dict):
                quoted_text = quote.get("text", "")
            else:
                quoted_text = getattr(quote, "text", "")
                
            if quoted_text:
                video_id = _extract_video_id(quoted_text)

    if not video_id:
        _notice(bot, accid, msg,
                f"Usage: /{download_type == 'video' and 'yt' or 'ytm'} <youtube_url_or_video_id>")
        return

    if _is_rate_limited(bot, accid, msg.from_id):
        _notice(bot, accid, msg, f"⏱ Please wait {RATE_LIMIT_SECONDS}s between downloads.")
        return

    t = threading.Thread(target=_run_download, args=(bot, accid, msg, video_id, download_type), daemon=True)
    t.start()


# ── Emoji reactions on a preview ──
# React to a link's preview with 📼 (video) or 💿 (audio) instead of typing /yt_ID or /ytm_ID.

def _env_bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


# ── Channel statistics and admin alerts (1.19.0) ──
# One row in `channel_attempts` per yt-dlp run (info / video / audio / section) with the channel name from
# DOWNLOAD_CONFIG_ORDER, the outcome class and the duration. Only the YouTube video id is stored, never a URL,
# chat, user, proxy or cookie. Reads: the admin block of /stats and the alert checks (one aggregating query each).
ALERT_ADMIN_ON_ALL_FAILED = _env_bool("ALERT_ADMIN_ON_ALL_FAILED", True)
ALERT_INTERVAL_MIN = _env_int("ALERT_INTERVAL_MIN", 30)
try:
    ALERT_CHANNEL_SUCCESS_MIN = min(100.0, max(0.0, float(os.getenv("ALERT_CHANNEL_SUCCESS_MIN") or 0)))
except ValueError:
    ALERT_CHANNEL_SUCCESS_MIN = 0.0
ALERT_CHANNEL_MIN_ATTEMPTS = 5          # fewer attempts in the last hour say nothing about a channel
ALERT_SOFT_CHECK_SECONDS = 300          # the soft (success rate) check runs at most this often, after a failed attempt

_stat_channel: contextvars.ContextVar = contextvars.ContextVar("stat_channel", default=None)
# Outcome classes of the attempts of the request in progress (memory only, no database): the verdict
# "every channel failed" is made from the whole set, not from the last channel's error.
_req_outcomes: contextvars.ContextVar = contextvars.ContextVar("req_outcomes", default=None)


def _begin_request() -> None:
    _req_outcomes.set([])

# Parallel to _PUBLIC_ERRORS (same order): the class of each known yt-dlp error.
_PUBLIC_ERROR_CLASSES = ("private", "unavailable", "signin", "unsupported", "live", "members", "copyright")
# Failures that say nothing about the channel: the video itself cannot be had. They are left out of the
# success rate and never make an "all routes failed" alert.
VIDEO_LEVEL_CLASSES = frozenset({"private", "unavailable", "unsupported", "live", "members", "copyright", "size"})


# Not a verdict on a channel: the bot was busy, or a stream error was repeated on the same channel (the repeat
# carries the real outcome). Left out of success rates, all-failed verdicts and alerts.
NEUTRAL_OUTCOMES = frozenset({"busy", "retried"})


def _error_class(text) -> str:
    """Outcome class of a raw yt-dlp error or of a user-facing error text, from the existing
    classification (_PUBLIC_ERRORS) plus stall, timeout, size limits, 403 and the rest as 'other'."""
    low = str(text or "").lower()
    if not low:
        return "other"
    if "download stalled" in low:
        return "stall"
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if low.startswith(BUSY_PREFIX.lower()):
        return "busy"
    if "no video in this post" in low or "no video could be found" in low:
        return "unsupported"
    # A sign-in demand is a channel answer even when the same text also says "unavailable"
    if "sign in to confirm" in low or "confirm you're not a bot" in low or "confirm you’re not a bot" in low:
        return "signin"
    # YouTube limiting an address or a region says something about the channel, not about the video; these
    # texts also contain "video unavailable", so they come before the known-error table
    if "sign in" not in low and ("try again later" in low or "rate-limited" in low or "rate limit" in low or "too many requests" in low):
        return "ratelimit"
    if "in your country" in low or "country/region" in low:
        return "geo"
    for (needles, _msg), cls in zip(_PUBLIC_ERRORS, _PUBLIC_ERROR_CLASSES):
        if any(n in low for n in needles):
            return cls
    for (_needles, msg), cls in zip(_PUBLIC_ERRORS, _PUBLIC_ERROR_CLASSES):
        if msg.lower() in low:  # the fixed user-facing text of a known error
            return cls
    if "exceeds" in low or "size limit" in low or "longer than" in low or "filesize" in low or "does not pass filter" in low:
        return "size"
    if "http error 403" in low or "forbidden" in low:
        return "forbidden"
    return "other"


TOO_MUCH_DATA_ERROR = "📦 The data for this link is too large to process."


def _is_limit_refusal(error) -> bool:
    """One of the bot's size or duration limits (not a timeout or stall, which also start with ⏱):
    another channel would get the same result, so none is tried."""
    text = str(error or "")
    return (text.startswith("📦") or text.startswith("⏱ This recording is too long")
            or (text.startswith("⏱") and "longer than" in text))


def _is_video_error(text) -> bool:
    """The error is about the video itself (no video in the post, private, removed, unavailable, members only,
    copyright, not yet live, unsupported link): the other channels would say the same, so the fallback loop stops
    at once. Sign-in demands, timeouts, stalls, 403, address limits ("try again later") and region blocks stay
    channel errors and the loop goes on. Size limits have their own handling and are not part of this."""
    cls = _error_class(text)
    return cls in VIDEO_LEVEL_CLASSES and cls != "size"


def _attempt_kind(cmd: list[str], long_transfer: bool) -> str:
    if "--dump-json" in cmd:
        return "info"
    if "--download-sections" in cmd:
        return "section"
    if "-x" in cmd:
        return "audio"
    return "video"


def _stat_video_id(url: str) -> str:
    m = YT_URL_RE.search(url or "")
    return m.group(1) if m else ""


def _channel_of(active_proxy, use_cookies: bool) -> str:
    """Channel name when the caller did not set one (a direct call outside the fallback loops)."""
    src = "direct" if not active_proxy else "ru" if active_proxy == RU_PROXY else "backup" if active_proxy == BACKUP_PROXY else "default"
    return f"{src}+cookies" if use_cookies else src


def _note_attempt(kind: str, video_id: str, channel: str, outcome: str, started: float) -> None:
    """One INSERT for the attempt; a failure of the statistics never reaches the download."""
    seen = _req_outcomes.get()
    if seen is not None:
        seen.append(outcome)
    try:
        database.add_channel_attempt(channel, kind, outcome, int((time.monotonic() - started) * 1000), video_id)
    except Exception as e:
        logger.debug(f"channel statistics: could not record an attempt: {type(e).__name__}")
        return
    if outcome != "ok" and outcome not in VIDEO_LEVEL_CLASSES and outcome not in NEUTRAL_OUTCOMES:
        _maybe_soft_alert()


def _all_failed_verdict(outcomes) -> bool:
    """True when the request failed because of the channels: at least one attempt failed for a channel reason
    and no channel gave a verdict about the video itself (private, unavailable, size, ...). A request with no
    attempts at all (Yandex without a token, bot busy) is not a channel failure either."""
    if not outcomes or any(o in VIDEO_LEVEL_CLASSES for o in outcomes):
        return False
    return any(o != "ok" and o not in NEUTRAL_OUTCOMES for o in outcomes)


def _note_all_failed(kind: str, video_id: str) -> None:
    """Every channel failed for this request: one row and, if allowed, the alert to the admin.
    Only YouTube requests count (other sites fail for their own reasons) and only by the attempt set."""
    try:
        outcomes = _req_outcomes.get()
        vid = _stat_video_id(_make_yt_url(video_id)) if video_id else ""
        if not vid or not _all_failed_verdict(outcomes):
            return
        database.add_channel_attempt("*", kind, "all_failed", 0, vid)
    except Exception as e:
        logger.debug(f"channel statistics: could not record a failed request: {type(e).__name__}")
        return
    if ALERT_ADMIN_ON_ALL_FAILED:
        _spawn(_alert_all_failed)


def _kind_of_request(download_type: str, start_time, end_time) -> str:
    return "section" if (start_time is not None or end_time is not None) else download_type


_alert_lock = threading.Lock()
_alert_state = {"all": 0.0, "soft_check": 0.0, "soft": {}}


def _notify_admin(text: str) -> bool:
    """Message to the admin's private chat, like the other admin notices."""
    b, accid = dc_bot_instance, dc_accid
    if b is None or accid is None:
        return False
    try:
        admin_contact = admin_key_contact_id(b, accid)
        if not admin_contact:
            return False
        admin_chat = b.rpc.create_chat_by_contact_id(accid, admin_contact)
        return _send(b, accid, admin_chat, text) is not None
    except Exception as e:
        logger.error(f"Failed to alert the admin: {e}")
        return False


def _pct(part: int, whole: int) -> int:
    return int(part * 100 / whole + 0.5)


def _reasons_text(outcomes: dict, top: int = 3) -> str:
    items = sorted(((n, o) for o, n in outcomes.items() if o not in ("ok", "all_failed")), reverse=True)[:top]
    return ", ".join(f"{o} {n}" for n, o in items)


def _alert_all_failed(now: float | None = None) -> bool:
    """At most one message per ALERT_INTERVAL_MIN; it counts the failed requests since the previous
    message and lists the reasons per channel. Returns whether a message was sent."""
    now = time.time() if now is None else now
    interval = ALERT_INTERVAL_MIN * 60
    with _alert_lock:
        last = _alert_state["all"]
        if now - last < interval:
            return False
        _alert_state["all"] = now
    ok = False
    try:
        ok = _alert_all_failed_send(last, now, interval)
    finally:
        if not ok:
            with _alert_lock:  # not sent: the next failure may try again
                if _alert_state["all"] == now:
                    _alert_state["all"] = max(last, now - interval + 60)  # try again in a minute
    return ok


def _alert_all_failed_send(last: float, now: float, interval: float) -> bool:
    since = last if last else now - interval
    counts = database.channel_outcome_counts(int(since), int(now) + 1)
    failed = sum(n for ch, o, n in counts if ch == "*" and o == "all_failed")
    per_channel: dict[str, dict] = {}
    for ch, o, n in counts:
        if ch != "*" and o != "ok":
            per_channel.setdefault(ch, {})[o] = n
    mins = max(1, int(round((now - since) / 60)))
    lines = [f"🚨 All download routes failed: {failed} request{'s' if failed != 1 else ''} in the last {mins} min."]
    for ch in sorted(per_channel):
        lines.append(f"• {ch}: {_reasons_text(per_channel[ch])}")
    lines.append("Details: /stats in this chat.")
    return _notify_admin("\n".join(lines))


def _maybe_soft_alert() -> None:
    if ALERT_CHANNEL_SUCCESS_MIN <= 0:
        return
    now = time.time()
    with _alert_lock:
        if now - _alert_state["soft_check"] < ALERT_SOFT_CHECK_SECONDS:
            return
        _alert_state["soft_check"] = now
    _spawn(_alert_low_success, now)


def _alert_low_success(now: float | None = None) -> bool:
    """Soft alert: a channel with >= 5 attempts in the last hour and a success rate below the threshold.
    Video-level failures (private, unavailable, size...) are not counted. Each channel at most once per interval."""
    if ALERT_CHANNEL_SUCCESS_MIN <= 0:
        return False
    now = time.time() if now is None else now
    per_channel: dict[str, dict] = {}
    for ch, o, n in database.channel_outcome_counts(int(now) - 3600):
        if ch != "*" and o not in VIDEO_LEVEL_CLASSES and o not in NEUTRAL_OUTCOMES:
            per_channel.setdefault(ch, {})[o] = n
    interval = ALERT_INTERVAL_MIN * 60
    lines = []
    due = []
    with _alert_lock:
        for ch in sorted(per_channel):
            outcomes = per_channel[ch]
            total = sum(outcomes.values())
            ok = outcomes.get("ok", 0)
            if total < ALERT_CHANNEL_MIN_ATTEMPTS or ok * 100.0 / total >= ALERT_CHANNEL_SUCCESS_MIN:
                continue
            if now - _alert_state["soft"].get(ch, 0.0) < interval:
                continue
            due.append((ch, _alert_state["soft"].get(ch)))
            _alert_state["soft"][ch] = now
            lines.append(f"• {ch}: {ok} of {total} succeeded ({_pct(ok, total)}%); {_reasons_text(outcomes)}")
    if not lines:
        return False
    sent = _notify_admin("⚠️ Download channel success rate is low (last hour):\n" + "\n".join(lines) + "\nDetails: /stats in this chat.")
    if not sent:
        with _alert_lock:  # not sent: the channels stay due
            for ch, previous in due:
                if previous is None:
                    _alert_state["soft"].pop(ch, None)
                else:
                    _alert_state["soft"][ch] = previous
    return sent


def _fmt_ms(ms) -> str:
    if ms is None:
        return "-"
    s = ms / 1000.0
    return f"{s:.0f}s" if s >= 10 else f"{s:.1f}s"


def _channel_stats_text(now: int | None = None) -> str:
    """Compact monospace block for /stats (admin, private chat): per channel attempts, success % (video-level
    failures not counted), median duration of successful attempts and the top error classes, for 24 h and 7 days."""
    rep = database.channel_stats_report(now)
    parts = []
    for label, win, idx in (("24 h", "24h", 2), ("7 days", "7d", 3)):
        per: dict[str, dict] = {}
        failed_all = 0
        for row in rep["counts"]:
            ch, o, n = row[0], row[1], row[idx]
            if not n:
                continue
            if ch == "*":
                failed_all += n if o == "all_failed" else 0
                continue
            per.setdefault(ch, {})[o] = n
        lines = [f"📡 Channels, last {label}"]
        if per:
            width = max(7, max(len(c) for c in per))
            body = [f"{'channel':<{width}} {'n':>4} {'ok':>4} {'med':>5}  top errors"]
            for ch in sorted(per):
                oc = per[ch]
                n = sum(oc.values())
                counted = n - sum(v for k, v in oc.items() if k in VIDEO_LEVEL_CLASSES or k in NEUTRAL_OUTCOMES)
                pct = f"{_pct(oc.get('ok', 0), counted)}%" if counted > 0 else "-"
                body.append(f"{ch:<{width}} {n:>4} {pct:>4} {_fmt_ms(rep['medians'].get((win, ch))):>5}  {_reasons_text(oc, 2)}")
            lines.append("```\n" + "\n".join(body) + "\n```")
        else:
            lines.append("no attempts recorded")
        lines.append(f"Requests failed on all channels: {failed_all}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def _norm_reaction(emoji: str) -> str:
    return (emoji or "").replace("\ufe0f", "").strip()


def _emoji_set(name: str, default: str) -> frozenset:
    raw = os.environ.get(name)
    if raw is None:
        raw = default
    return frozenset(e for e in (_norm_reaction(x) for x in raw.replace(" ", ",").split(",")) if e)


# Setting a list to an empty value turns that reaction off.
REACTION_VIDEO_EMOJI = _emoji_set("REACTION_VIDEO_EMOJI", "📼,🎬,📹")
REACTION_AUDIO_EMOJI = _emoji_set("REACTION_AUDIO_EMOJI", "💿,🎵,🎧")
# Deliver a reaction-started download as a reply to the preview and edit the preview (core cannot
# replace an attachment, only the text of a sent message). Off: a plain separate message, preview untouched.
REACTION_EDIT_PREVIEW = _env_bool("REACTION_EDIT_PREVIEW", True)

_VIDEO_CMD_RE = re.compile(r"/yt_\S+")
_AUDIO_CMD_RE = re.compile(r"/ytm_\S+")

_seen_reactions: dict[tuple[int, int], frozenset] = {}
_seen_reactions_lock = threading.Lock()
_reaction_jobs: set[tuple[int, str]] = set()
_reaction_jobs_lock = threading.Lock()
MAX_REACTION_JOBS = 8          # reaction downloads running or waiting at once; more get a ⏱ reaction
_preview_edit_lock = threading.Lock()   # video and audio of one preview can finish together


def _preview_commands(text: str) -> dict[str, str]:
    """{"video": "/yt_ID...", "audio": "/ytm_ID..."}: the first of each in `text`. Only ever called on the
    button line the bot built itself (the title above it comes from the video's page and may contain
    anything); a reaction later looks the commands up in the database, never in the message text."""
    out = {}
    for kind, rx in (("video", _VIDEO_CMD_RE), ("audio", _AUDIO_CMD_RE)):
        m = rx.search(text or "")
        if m:
            out[kind] = m.group(0)
    return out


def _new_reaction_kinds(msg_id: int, contact_id: int, emojis) -> list[str]:
    """"video"/"audio" for the reactions added since the last event (removing and re-adding works)."""
    trigger = REACTION_VIDEO_EMOJI | REACTION_AUDIO_EMOJI
    current = frozenset(e for e in (_norm_reaction(e) for e in (emojis or [])) if e in trigger)
    with _seen_reactions_lock:
        previous = _seen_reactions.get((msg_id, contact_id), frozenset())
        if current:
            _seen_reactions[(msg_id, contact_id)] = current
        else:
            _seen_reactions.pop((msg_id, contact_id), None)
        if len(_seen_reactions) > 2000:
            for k in list(_seen_reactions)[:1000]:
                _seen_reactions.pop(k, None)
    kinds = []
    for e in sorted(current - previous):
        kind = "video" if e in REACTION_VIDEO_EMOJI else "audio" if e in REACTION_AUDIO_EMOJI else None
        if kind and kind not in kinds:
            kinds.append(kind)
    return kinds


def _mark_preview_sent(bot, accid, preview_id: int, download_type: str):
    """Edit the preview after its download was delivered: the clicked button becomes "✅ ... sent",
    the other buttons stay. Core only edits the text of a message, never its attachment."""
    kind = "audio" if download_type == "audio" else "video"
    try:
        token = (database.get_preview(preview_id) or {}).get(kind)
        if not token:
            return
        with _preview_edit_lock:   # read, change, write: two finishing downloads must not undo each other
            text = bot.rpc.get_message(accid, preview_id).text or ""
            lines = text.split("\n")
            # the buttons are the last lines; a title above them may contain anything
            for i in range(len(lines) - 1, -1, -1):
                if token not in lines[i]:
                    continue
                parts = lines[i].split("   ")
                for j, part in enumerate(parts):
                    if token in part:
                        label = part.replace(token, "").strip()
                        parts[j] = f"✅ {label} sent below ⬇️"
                lines[i] = "   ".join(parts)
                bot.rpc.send_edit_request(accid, preview_id, "\n".join(lines))
                break
    except Exception as e:
        logger.warning(f"Could not edit preview {preview_id} after the download: {e}")


def _run_reaction_download(bot, accid, msg, video_id, download_type, key):
    try:
        _run_download(bot, accid, msg, video_id, download_type, edit_preview=REACTION_EDIT_PREVIEW)
    finally:
        with _reaction_jobs_lock:
            _reaction_jobs.discard(key)


def _handle_download_reaction(bot, accid, chat_id: int, msg_id: int, contact_id: int, kind: str):
    """Start the download listed on a preview, as if `contact_id` had sent /yt_ID or /ytm_ID."""
    token = (database.get_preview(msg_id) or {}).get(kind)    # only previews the bot itself sent
    if not token:
        return
    download_type = "audio" if kind == "audio" else "video"
    key = (msg_id, download_type)
    with _reaction_jobs_lock:
        if key in _reaction_jobs:
            return  # this preview is already being downloaded
        if len(_reaction_jobs) >= MAX_REACTION_JOBS:
            full = True
        else:
            full = False
            _reaction_jobs.add(key)
    if full:
        _react(bot, accid, msg_id, "⏱")
        return
    started = False
    try:
        preview = bot.rpc.get_message(accid, msg_id)
        if preview.from_id != DC_CONTACT_ID_SELF or preview.chat_id != chat_id:
            return
        contact = bot.rpc.get_contact(accid, contact_id)
        if getattr(contact, "is_blocked", False):
            return
        if _is_bot_blocked(bot, accid, dc_types.Message({"fromId": contact_id, "isBot": bool(getattr(contact, "is_bot", False))})):
            return
        prefix = "/ytm" if download_type == "audio" else "/yt"
        payload = token[len(prefix):].lstrip("_").strip()
        video_id = _extract_video_id(payload) if payload else None
        if not video_id:
            return
        if _is_rate_limited(bot, accid, contact_id):
            _react(bot, accid, msg_id, "⏱")
            return
        # the same shape as a command message: the preview is the request, the reactor the sender
        req = dc_types.Message({"id": msg_id, "chatId": preview.chat_id, "fromId": contact_id,
                                "text": preview.text, "viewtype": "Text"})
        logger.info(f"Reaction download ({download_type}) of {video_id} on preview {msg_id} by {contact_id}")
        t = threading.Thread(target=_run_reaction_download, args=(bot, accid, req, video_id, download_type, key), daemon=True)
        t.start()
        started = True
    finally:
        if not started:
            with _reaction_jobs_lock:
                _reaction_jobs.discard(key)


@dc_cli.on(RawEvent(EventType.REACTIONS_CHANGED))
def on_reactions_changed(bot, accid, event):
    if accid != dc_accid or event.contact_id == DC_CONTACT_ID_SELF:
        return
    if not (REACTION_VIDEO_EMOJI or REACTION_AUDIO_EMOJI):
        return
    try:
        if database.get_preview(event.msg_id) is None:
            return      # not one of our previews: no RPC, nothing remembered
        reactions = bot.rpc.get_message_reactions(accid, event.msg_id)
        by_contact = (reactions.get("reactions_by_contact") if isinstance(reactions, dict) else None) or {}
        emojis = by_contact.get(event.contact_id)
        if emojis is None:
            emojis = by_contact.get(str(event.contact_id), [])
        for kind in _new_reaction_kinds(event.msg_id, event.contact_id, emojis):
            _handle_download_reaction(bot, accid, event.chat_id, event.msg_id, event.contact_id, kind)
    except Exception as e:
        logger.error(f"Error handling reaction on message {event.msg_id}: {e}")


# ── Delta Chat command handlers ──

@dc_cli.on(events.NewMessage(command="/yt", is_bot=None))
def yt_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    _handle_download_command(bot, accid, event, "video", event.msg.text)


@dc_cli.on(events.NewMessage(command="/ytm", is_bot=None))
def ytm_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    _handle_download_command(bot, accid, event, "audio", event.msg.text)


@dc_cli.on(events.NewMessage(command="/ytms", is_bot=None))
def ytms_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    msg = event.msg
    if _is_duplicate_msg(msg.id, "cmd"):
        return

    logger.info(f"Received /ytms command in chat {msg.chat_id} from {msg.from_id}")

    if getattr(msg, "is_forwarded", False):
        # a forwarded text comes from the admin's contact id but was written by someone else
        _notice(bot, accid, msg, "❌ /ytms does not run on forwarded messages. Type the command yourself.")
        return

    if not _is_dc_admin(bot, accid, msg.from_id):
        _notice(bot, accid, msg, "❌ Only the bot administrator can use /ytms.")
        return

    payload = (msg.text or "").strip()
    video_id = None
    stripped_payload = payload
    if payload.startswith("/ytms"):
        stripped_payload = payload[len("/ytms"):]
        if stripped_payload.startswith("_"):
            stripped_payload = stripped_payload[1:]
        stripped_payload = stripped_payload.strip()

    if stripped_payload:
        video_id = _extract_video_id(stripped_payload)

    if not video_id:
        quote = getattr(msg, "quote", None) or (msg.get("quote") if isinstance(msg, dict) else None)
        if quote:
            quoted_text = ""
            if isinstance(quote, dict):
                quoted_text = quote.get("text", "")
            else:
                quoted_text = getattr(quote, "text", "")
            if quoted_text:
                video_id = _extract_video_id(quoted_text)

    if not video_id:
        _send(bot, accid, msg.chat_id, "Usage: /ytms <youtube_url_or_video_id>")
        return

    t = threading.Thread(target=_run_ytms, args=(bot, accid, msg, video_id), daemon=True)
    t.start()


@dc_cli.on(events.NewMessage(command="/yts", is_bot=None))
def yts_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    msg = event.msg
    if _is_duplicate_msg(msg.id, "cmd"):
        return

    logger.info(f"Received /yts command in chat {msg.chat_id} from {msg.from_id}")

    if getattr(msg, "is_forwarded", False):
        # a forwarded text comes from the admin's contact id but was written by someone else
        _notice(bot, accid, msg, "❌ /yts does not run on forwarded messages. Type the command yourself.")
        return

    if not _is_dc_admin(bot, accid, msg.from_id):
        _notice(bot, accid, msg, "❌ Only the bot administrator can use /yts.")
        return

    payload = (msg.text or "").strip()
    video_id = None
    stripped_payload = payload
    if payload.startswith("/yts"):
        stripped_payload = payload[len("/yts"):]
        if stripped_payload.startswith("_"):
            stripped_payload = stripped_payload[1:]
        stripped_payload = stripped_payload.strip()

    if stripped_payload:
        video_id = _extract_video_id(stripped_payload)

    if not video_id:
        quote = getattr(msg, "quote", None)
        quoted_text = getattr(quote, "text", "") if quote else ""
        if quoted_text:
            video_id = _extract_video_id(quoted_text)

    if not video_id:
        _send(bot, accid, msg.chat_id, "Usage: /yts <youtube_url_or_video_id>")
        return

    t = threading.Thread(target=_run_yts, args=(bot, accid, msg, video_id), daemon=True)
    t.start()


def _cookies_reply(bot, accid, msg):
    """Merge the attached cookies.txt (see apply_cookie_upload), delete the attachment message and
    report counts per domain and the YouTube session check. Never logs or sends a cookie value."""
    path = getattr(msg, "file", None)
    try:
        if not path or not os.path.isfile(path):
            _send(bot, accid, msg.chat_id, "Usage: send your Netscape cookies.txt as an attachment with the caption /cookies "
                  "(a text file, up to %d KB)." % (COOKIES_UPLOAD_MAX_BYTES // 1024))
            return
        if os.path.getsize(path) > COOKIES_UPLOAD_MAX_BYTES:
            raise CookieUploadError(f"the file is larger than {COOKIES_UPLOAD_MAX_BYTES // 1024} KB")
        with open(path, "rb") as f:
            raw = f.read(COOKIES_UPLOAD_MAX_BYTES + 1)
        stats = apply_cookie_upload(raw)
    except CookieUploadError as e:
        logger.info(f"/cookies upload refused: {e}")
        _send(bot, accid, msg.chat_id, f"❌ Cookies not changed: {e}.")
        return
    except Exception as e:
        logger.error(f"/cookies failed: {type(e).__name__}")
        _send(bot, accid, msg.chat_id, "❌ Could not update data/cookies.txt. Check the server log.")
        return
    deleted = False
    try:
        bot.rpc.delete_messages(accid, [msg.id])
        deleted = True
    except Exception as e:
        logger.debug(f"/cookies: could not delete the attachment message: {e}")
    logger.info("/cookies: merged %d domains" % len(stats))
    _status_cache.pop("youtube", None)
    try:
        ok, detail = _cached_status("youtube", _check_youtube_status)
    except Exception as e:
        ok, detail = False, f"check failed ({type(e).__name__})"
    text = "✅ Cookies merged.\n" + _cookie_stats_text(stats)
    text += f"\n\n{'🟢' if ok else '🔴'} YouTube: {'logged in' if ok else 'not logged in'} ({detail})"
    if not deleted:
        text += "\n\n⚠️ Delete your cookies.txt message from this chat yourself."
    _send(bot, accid, msg.chat_id, text)


@dc_cli.on(events.NewMessage(command="/cookies", is_bot=None))
def cookies_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    msg = event.msg
    if _is_duplicate_msg(msg.id, "cmd"):
        return
    logger.info(f"Received /cookies command in chat {msg.chat_id} from {msg.from_id}")
    if getattr(msg, "is_forwarded", False):
        _notice(bot, accid, msg, "❌ /cookies does not run on forwarded messages. Send the file yourself.")
        return
    if not _is_dc_admin(bot, accid, msg.from_id):
        _notice(bot, accid, msg, "❌ Only the bot administrator can use /cookies.")
        return
    if not _is_private_chat(bot, accid, msg.chat_id):
        _send(bot, accid, msg.chat_id, "❌ /cookies works only in a private chat with the bot.")
        return
    _spawn(_cookies_reply, bot, accid, msg)


HELP_PRIVATE_NOTE = "\n\n💬 Sent privately because you asked in a group. Use /help@yt there to show it to everyone."

def _get_help_chat_id(bot, accid, msg):
    """Plain /help in a group is answered privately to the sender so several bots
    don't flood the group; /help@<bot> is still answered in the group itself."""
    cmd = msg.text.split(maxsplit=1)[0] if msg.text else ""
    if "@" in cmd or _is_private_chat(bot, accid, msg.chat_id):
        return msg.chat_id
    return bot.rpc.create_chat_by_contact_id(accid, msg.from_id)

@dc_cli.on(events.NewMessage(command="/help"))
def help_command(bot, accid, event):
    msg = event.msg
    logger.info(f"Received /help command in chat {msg.chat_id} from {msg.from_id}")
    is_admin = _is_dc_admin(bot, accid, msg.from_id)
    if not is_admin and not _reply_allowed(msg.from_id, "help", INFO_COMMAND_LIMIT):
        return
    if is_admin:
        # the admin's help includes a Navidrome check (cached, but the first one takes a network round trip)
        _spawn(_help_reply, bot, accid, msg)
    else:
        _help_reply(bot, accid, msg)


def _help_reply(bot, accid, msg):
    help_text = _get_help_text(bot, accid, msg.from_id)
    chat_id = _get_help_chat_id(bot, accid, msg)
    if chat_id != msg.chat_id:
        help_text += HELP_PRIVATE_NOTE
    _send(bot, accid, chat_id, help_text)


@dc_cli.on(events.NewMessage(command="/transports"))
def transports_command(bot, accid, event):
    """Show configured transports (mail relays) and their status."""
    msg = event.msg
    logger.info(f"Received /transports command in chat {msg.chat_id} from {msg.from_id}")
    if getattr(msg, "is_forwarded", False):
        # a forwarded text comes from the admin's contact id but was written by someone else
        _notice(bot, accid, msg, "❌ /transports does not run on forwarded messages. Type the command yourself.")
        return

    if not _is_dc_admin(bot, accid, msg.from_id):
        _notice(bot, accid, msg, "❌ Only the bot administrator can use /transports.")
        return

    try:
        transports = bot.rpc.list_transports(accid)
    except Exception as e:
        logger.error(f"Failed to list transports: {e}")
        _send(bot, accid, msg.chat_id, "❌ Failed to list transports. Check server logs for details.")
        return

    if not transports:
        _send(bot, accid, msg.chat_id, "No transports configured.")
        return

    # Which relay the core really sends through, its send queue, and per-relay
    # incoming status and storage (see transports_view.py).
    reply = transports_view.build_transports_report(bot.rpc, accid, transports)
    _send(bot, accid, msg.chat_id, reply)

def _parse_chat_info_is_private(chat_info) -> bool:
    if isinstance(chat_info, dict):
        chat_type = chat_info.get("chatType") or chat_info.get("chat_type")
        if isinstance(chat_type, str) and chat_type.lower() == "single":
            return True
        type_val = chat_info.get("type")
        if type_val in (1, "1"):
            return True
    else:
        chat_type = getattr(chat_info, "chat_type", None) or getattr(chat_info, "chatType", None)
        if isinstance(chat_type, str) and chat_type.lower() == "single":
            return True
        type_val = getattr(chat_info, "type", None)
        if type_val in (1, "1"):
            return True
    return False

def _is_private_chat(bot, accid, chat_id) -> bool:
    # 1. Try get_basic_chat_info
    try:
        chat_info = bot.rpc.get_basic_chat_info(accid, chat_id)
        if chat_info:
            return _parse_chat_info_is_private(chat_info)
    except Exception as e:
        logger.debug(f"get_basic_chat_info failed: {e}")

    # 2. Fallback to get_full_chat_by_id
    try:
        chat_info = bot.rpc.get_full_chat_by_id(accid, chat_id)
        if chat_info:
            return _parse_chat_info_is_private(chat_info)
    except Exception as e:
        logger.debug(f"get_full_chat_by_id failed: {e}")

    # 3. Ultimate fallback: get_chat_contacts length check
    try:
        contacts = bot.rpc.get_chat_contacts(accid, chat_id)
        if isinstance(contacts, list) and len(contacts) == 1:
            return True
    except Exception as e:
        logger.error(f"get_chat_contacts failed: {e}")

    return False

@dc_cli.on(events.NewMessage(command="/addtransport"))
def addtransport_command(bot, accid, event):
    """Add a backup mail relay (transport). Admin only."""
    msg = event.msg
    if getattr(msg, "is_forwarded", False):
        # a forwarded text comes from the admin's contact id but was written by someone else
        _notice(bot, accid, msg, "❌ /addtransport does not run on forwarded messages. Type the command yourself.")
        return

    if not _is_dc_admin(bot, accid, msg.from_id):
        _notice(bot, accid, msg, "❌ Only the bot administrator can use /addtransport.")
        return

    if not _is_private_chat(bot, accid, msg.chat_id):
        _send(bot, accid, msg.chat_id, "❌ For security reasons, /addtransport can only be used in a private 1:1 chat with the bot.")
        return

    payload = event.payload.strip() if event.payload else ""
    if not payload:
        _send(bot, accid, msg.chat_id, 
            "Usage:\n"
            "/addtransport DCACCOUNT:server.example\n"
            "/addtransport user@example.com password123"
        )
        return

    try:
        if payload.startswith("DCACCOUNT:"):
            bot.rpc.add_transport_from_qr(accid, payload)
            _send(bot, accid, msg.chat_id, "✅ Backup transport added via chatmail URI.")
        else:
            parts = payload.split(None, 1)
            if len(parts) < 2:
                _send(bot, accid, msg.chat_id, 
                    "❌ For email accounts, provide both address and password:\n"
                    "/addtransport user@example.com password123"
                )
                return
            addr, password = parts[0], parts[1]
            bot.rpc.add_or_update_transport(accid, {"addr": addr, "password": password})
            _send(bot, accid, msg.chat_id, f"✅ Backup transport `{addr}` added.")
    except Exception as e:
        logger.error(f"Failed to add transport: {e}")
        _send(bot, accid, msg.chat_id, "❌ Failed to add transport. Check server logs for details.")

RELAY_SELECTION_NOTE = (
    "Since core 2.61 the core picks the sending relay itself: it tries the newest relay first "
    "and falls back to the next one if a relay is unreachable. "
    "Use /addtransport and /rmtransport to control relays."
)


@dc_cli.on(events.NewMessage(command="/setprimary"))
def setprimary_command(bot, accid, event):
    """Deprecated: the core no longer uses configured_addr to pick the SMTP relay."""
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _notice(bot, accid, msg, "❌ Only the bot administrator can use /setprimary.")
        return
    _send(bot, accid, msg.chat_id, f"⚠️ /setprimary is deprecated and disabled. {RELAY_SELECTION_NOTE}")

@dc_cli.on(events.NewMessage(command="/resilient"))
def resilient_command(bot, accid, event):
    """Deprecated: relay failover is handled by the core."""
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _notice(bot, accid, msg, "❌ Only the bot administrator can use /resilient.")
        return
    _send(bot, accid, msg.chat_id, f"⚠️ /resilient is deprecated and disabled. {RELAY_SELECTION_NOTE}")

@dc_cli.on(events.NewMessage(command="/rmtransport"))
def rmtransport_command(bot, accid, event):
    """Remove a mail relay (transport). Admin only."""
    msg = event.msg
    if getattr(msg, "is_forwarded", False):
        # a forwarded text comes from the admin's contact id but was written by someone else
        _notice(bot, accid, msg, "❌ /rmtransport does not run on forwarded messages. Type the command yourself.")
        return

    if not _is_dc_admin(bot, accid, msg.from_id):
        _notice(bot, accid, msg, "❌ Only the bot administrator can use /rmtransport.")
        return

    if not _is_private_chat(bot, accid, msg.chat_id):
        _send(bot, accid, msg.chat_id, "❌ For security reasons, /rmtransport can only be used in a private 1:1 chat with the bot.")
        return

    addr = event.payload.strip() if event.payload else ""
    if not addr:
        _send(bot, accid, msg.chat_id, "Usage: /rmtransport user@example.com")
        return

    try:
        transports = bot.rpc.list_transports(accid)
        transport_addrs = []
        for t in transports:
            a = t.get('addr', '') if isinstance(t, dict) else getattr(t, 'addr', '')
            transport_addrs.append(a)
        if len(transport_addrs) <= 1:
            _send(bot, accid, msg.chat_id, "❌ Cannot remove the last transport.")
            return
        if addr not in transport_addrs:
            _send(bot, accid, msg.chat_id, f"❌ Transport `{addr}` not found.")
            return
    except Exception as e:
        logger.error(f"Failed to check transports: {e}")
        _send(bot, accid, msg.chat_id, "❌ Failed to check transports. Check server logs for details.")
        return

    try:
        bot.rpc.delete_transport(accid, addr)
        _send(bot, accid, msg.chat_id, f"✅ Transport `{addr}` removed.")
    except Exception as e:
        logger.error(f"Failed to remove transport: {e}")
        _send(bot, accid, msg.chat_id, "❌ Failed to remove transport. Check server logs for details.")


def _spawn(target, *args):
    """Run a handler's slow part in a daemon thread (tests replace this with a direct call)."""
    threading.Thread(target=target, args=args, daemon=True).start()


@dc_cli.on(events.NewMessage(command="/stats"))
def stats_command(bot, accid, event):
    """Everyone gets the counters at once. The admin part runs network checks (cached for a few
    minutes), so for the admin the reply is built in a thread and the event thread stays free."""
    if _is_dc_admin(bot, accid, event.msg.from_id):
        _spawn(_stats_reply, bot, accid, event, True)
    elif _reply_allowed(event.msg.from_id, "stats", INFO_COMMAND_LIMIT):
        _stats_reply(bot, accid, event, False)


def _stats_reply(bot, accid, event, is_admin):
    s = database.get_stats()
    videos = s["by_type"].get("video", 0)
    audios = s["by_type"].get("audio", 0)
    os.makedirs(CACHE_DIR, exist_ok=True)
    usage = shutil.disk_usage(CACHE_DIR if os.path.exists(CACHE_DIR) else ".")
    free_gb = usage.free / (1024**3)
    total_gb = usage.total / (1024**3)
    free_pct = (usage.free / usage.total) * 100

    # Log for debugging
    addr = "unknown"
    try:
        c = bot.rpc.get_contact(accid, event.msg.from_id)
        addr = c.address
    except: pass
    
    admin_email = database.get_config("admin_dc_email")
    admin_fp = database.get_admin_fingerprint()
    logger.info(f"Stats requested by {addr} (id={event.msg.from_id}), is_admin={is_admin} [AdminConfig: email={admin_email}, fp={admin_fp}]")

    reply = (
        f"📊 **YT Bot Statistics**\n\n"
        f"Total downloads: {s['total']} ({videos} video, {audios} audio)\n"
        f"Last 24h: {s['last_24h']}\n"
        f"Total data: {_format_size(s['total_size'])}\n"
    )

    if is_admin:
        yt_ok, yt_msg = _cached_status("youtube", _check_youtube_status)
        yt_icon = "🟢" if yt_ok else "🔴" if ("expired" in yt_msg.lower() or "error" in yt_msg.lower() or "flagged" in yt_msg.lower() or "failed" in yt_msg.lower() or "blocked" in yt_msg.lower() or "captcha" in yt_msg.lower()) else "⚪"

        ym_ok, ym_msg = _cached_status("yandex", _check_yandex_status)
        ym_icon = "🟢" if ym_ok else "🟡" if "inactive" in ym_msg.lower() else "🔴" if ("expired" in ym_msg.lower() or "error" in ym_msg.lower() or "failed" in ym_msg.lower() or "blocked" in ym_msg.lower() or "captcha" in ym_msg.lower()) else "⚪"

        nav_ok, nav_msg = _cached_status("navidrome", _check_navidrome_status)
        nav_icon = "🟢" if nav_ok else "🔴" if ("error" in nav_msg.lower() or "failed" in nav_msg.lower()) else "⚪"
        jf_ok, jf_msg = _cached_status("jellyfin", _check_jellyfin_status)
        jf_icon = "🟢" if jf_ok else "🔴" if ("error" in jf_msg.lower() or "failed" in jf_msg.lower()) else "⚪"
        reply += (
            f"\n💾 **Disk Space (Admin only)**\n"
            f"Free: {free_gb:.1f} GB of {total_gb:.1f} GB ({free_pct:.1f}%)\n"
            f"\n▶️ **YouTube:** {yt_icon} {yt_msg}\n"
            f"🎵 **Yandex Music:** {ym_icon} {ym_msg}\n"
            f"📻 **Navidrome:** {nav_icon} {nav_msg}\n"
            f"🎞 **Jellyfin:** {jf_icon} {jf_msg}\n"
        )
        # Channel statistics: the admin in a private chat only (never in a group, never for others)
        if _is_private_chat(bot, accid, event.msg.chat_id):
            try:
                reply += "\n" + _channel_stats_text()
            except Exception as e:
                logger.error(f"Channel statistics failed: {e}")
    _send(bot, accid, event.msg.chat_id, reply)


@dc_cli.on(events.NewMessage(command="/donate"))
def donate_command(bot, accid, event):
    msg = event.msg
    if not _reply_allowed(msg.from_id, "donate", INFO_COMMAND_LIMIT):
        return
    _send(bot, accid, msg.chat_id,
          "❤️ Support Bot Development\n\n"
          "If you find this bot useful, you can support its development:\n\n"
          "☕️ Ko-fi: https://ko-fi.com/gluek (🌍 world cards, paypal)\n"
          "🚀 Tribute: https://web.tribute.tg/d/IWb (🇷🇺 russian cards, SBP)\n\n"
          "Thank you! 🙏")


@dc_cli.on(events.NewMessage(command="/initadmin"))
def initadmin_command(bot, accid, event):
    msg = event.msg
    if getattr(msg, "is_forwarded", False):
        # claiming the bot has to be typed by the person who claims it
        _notice(bot, accid, msg, "❌ /initadmin does not run on forwarded messages. Type the command yourself.")
        return

    if not _is_private_chat(bot, accid, msg.chat_id):
        _send(bot, accid, msg.chat_id, "❌ For security reasons, /initadmin can only be used in a private 1:1 chat with the bot.")
        return

    admin_email = database.get_config("admin_dc_email")
    admin_fp = database.get_admin_fingerprint()

    if admin_email or admin_fp:
        _send(bot, accid, msg.chat_id, "❌ Admin is already set. Use `set_admin.py` on the server to change.")
        return

    contact = bot.rpc.get_contact(accid, msg.from_id)
    email = contact.address

    # The admin is identified by key, so there is nothing to claim with a contact that has no key yet.
    fp = _get_contact_fingerprint(bot, accid, msg.from_id, contact=contact)
    if not fp:
        _send(bot, accid, msg.chat_id,
              "❌ I cannot see your encryption key yet, so I cannot tell who you are. "
              "Send me another message from your Delta Chat app (with encryption enabled) and run /initadmin again.")
        return
    first_fp = fp.split(',')[0]
    database.set_admin_fingerprint(first_fp)
    database.set_config("admin_dc_email", email)
    _send(bot, accid, msg.chat_id,
          f"✅ You are now the admin!\n\nEmail: `{email}`\nFingerprint: `{first_fp[-8:]}`")


def _get_help_text(bot, accid, from_id, include_status=True):
    contact = bot.rpc.get_contact(accid, from_id)
    sender_email = contact.address

    help_text = (
        f"👋 Hi {sender_email}!\n\n"
        f"🤖 **YouTube Bot v{VERSION}**\n"
        f"I download YouTube videos and audio.\n\n"
        f"**Commands:**\n"
        f"/yt <url> — Download video (MP4 360-480p, ≤{MAX_FILESIZE_MB}MB)\n"
        f"/yt_<video_id> — Download video by ID\n"
        f"/ytm <url> — Download audio (Opus 128kbps stereo < 10 min, 64kbps mono >= 10 min, ≤{MAX_FILESIZE_MB}MB)\n"
        f"/ytm_<video_id> — Download audio by ID\n"
        f"/stats — Download statistics\n"
        f"/donate — Support development ❤️\n"
        f"/help — This message\n\n"
        f"💡 _You can also just paste a YouTube link and I'll show you download options._\n\n"
        f"⏱ Max duration: video {MAX_DURATION_VIDEO // 60}m, audio {MAX_DURATION_AUDIO // 60}m | Max file: {MAX_FILESIZE_MB} MB\n"
    )

    admin_email = database.get_config("admin_dc_email")
    admin_fp = database.get_admin_fingerprint()
    is_actually_admin = _is_dc_admin(bot, accid, from_id)
    
    if not admin_email:
        help_text += "\n/initadmin — Claim bot ownership\n"
    elif is_actually_admin:
        fp_suffix = f" ({admin_fp[-8:].upper()})" if admin_fp else ""
        help_text += f"\n👑 **Admin:** `{admin_email}`{fp_suffix}\n"
        if include_status:
            nav_ok, nav_msg = _cached_status("navidrome", _check_navidrome_status)
            nav_icon = "🟢" if nav_ok else "🔴" if ("error" in nav_msg.lower() or "failed" in nav_msg.lower()) else "⚪"
            help_text += f"📻 **Navidrome:** {nav_icon} `{nav_msg}`\n"
            jf_ok, jf_msg = _cached_status("jellyfin", _check_jellyfin_status)
            jf_icon = "🟢" if jf_ok else "🔴" if ("error" in jf_msg.lower() or "failed" in jf_msg.lower()) else "⚪"
            help_text += f"🎞 **Jellyfin:** {jf_icon} `{jf_msg}`\n"
        help_text += "\n**Admin Commands:**\n"
        help_text += "/ytms <url> — Save audio to Navidrome library\n"
        help_text += "/ytms_<video_id> — Save audio to Navidrome by ID\n"
        help_text += f"/yts <url> — Save video to Jellyfin library (up to {YTS_MAX_HEIGHT}p, {YTS_MAX_SECONDS // 60} min, {_format_size(YTS_MAX_BYTES)})\n"
        help_text += "/yts_<video_id> — Save video to Jellyfin by ID\n"
        help_text += "/cookies — Attach a Netscape cookies.txt with this caption to update YouTube cookies\n"
        help_text += "/transports — Show configured mail relays & stats\n"
        help_text += "/addtransport — Add a backup mail relay\n"
        help_text += "/rmtransport <addr> — Remove a mail relay\n"

    return help_text


# ── YouTube link auto-detection and /yt_ID, /ytm_ID handlers ──

# ── Link auto-info limits (finding H3) ──
# Every message with a link starts a thread that may run yt-dlp, fetch a thumbnail and post a
# message with an attachment to the whole chat. Per user and per chat sliding windows keep one
# chatty member from using up the bot, the mail relay's send quota and the YouTube account.

_link_info_hits: dict[tuple[str, int], collections.deque] = {}
_link_info_lock = threading.Lock()
_link_info_threads = threading.BoundedSemaphore(MAX_LINK_INFO_THREADS)
_link_info_dropped = {"rate": 0, "busy": 0}
_link_shown: dict[tuple[int, str], float] = {}


def _window_ok(key, limit_window, now: float) -> bool:
    limit, window = limit_window
    dq = _link_info_hits.get(key)
    if dq is None:
        return True
    while dq and now - dq[0] >= window:
        dq.popleft()
    return len(dq) < limit


def _link_info_allowed(chat_id: int, from_id: int, now: float | None = None) -> bool:
    """True and records the request if this user and this chat are under their link-info limits."""
    now = time.monotonic() if now is None else now
    ukey, ckey = ("u", from_id), ("c", chat_id)
    with _link_info_lock:
        if not (_window_ok(ukey, LINK_INFO_USER_LIMIT, now) and _window_ok(ckey, LINK_INFO_CHAT_LIMIT, now)):
            _link_info_dropped["rate"] += 1
            return False
        for key in (ukey, ckey):
            _link_info_hits.setdefault(key, collections.deque()).append(now)
        _prune_hits(now)
        return True


NOTICE_LIMIT = (1, 60)         # "please wait", usage and refusal notices: one of a kind per user per minute
INFO_COMMAND_LIMIT = (3, 60)   # /help, /stats, /donate answers per user per minute


def _reply_allowed(from_id: int, kind: str, limit: tuple[int, int] = NOTICE_LIMIT, now: float | None = None) -> bool:
    """True and records the reply if this user is under the limit for this kind of reply."""
    now = time.monotonic() if now is None else now
    key = ("r", kind, from_id)
    with _link_info_lock:
        if not _window_ok(key, limit, now):
            return False
        _link_info_hits.setdefault(key, collections.deque()).append(now)
        _prune_hits(now)
        return True


def _prune_hits(now: float) -> None:
    """Forget idle rate-limit entries. The caller holds _link_info_lock."""
    if len(_link_info_hits) > 1000:
        for key in [k for k, dq in _link_info_hits.items() if not dq or now - dq[-1] > 120]:
            del _link_info_hits[key]


def _notice(bot, accid, msg, text: str) -> None:
    """A short reply anyone can provoke (wait, usage, refusal): the same text is not repeated to a user
    within its window."""
    if _reply_allowed(msg.from_id, text):
        _send(bot, accid, msg.chat_id, text)


def _mark_link_shown(chat_id: int, video_id: str, now: float | None = None) -> bool:
    """Record that link info for this link is shown in this chat; True if it was shown there recently."""
    now = time.monotonic() if now is None else now
    key = (chat_id, video_id)
    with _link_info_lock:
        last = _link_shown.get(key)
        _link_shown[key] = now
        if len(_link_shown) > 500:
            for k in [k for k, t in _link_shown.items() if now - t > LINK_INFO_REPEAT_SECONDS]:
                del _link_shown[k]
        return last is not None and now - last < LINK_INFO_REPEAT_SECONDS


def _start_link_info(bot, accid, msg, target, args) -> bool:
    """Start a link-info thread unless the user or chat is over its limit or too many are running."""
    if not _link_info_allowed(msg.chat_id, msg.from_id):
        logger.info(f"Link info rate limit: ignoring link from {msg.from_id} in chat {msg.chat_id}")
        return False
    if not _link_info_threads.acquire(blocking=False):
        _link_info_dropped["busy"] += 1
        logger.info(f"Link info busy ({MAX_LINK_INFO_THREADS} running): ignoring link in chat {msg.chat_id}")
        return False

    def _run():
        try:
            target(*args)
        finally:
            _link_info_threads.release()

    try:
        _react(bot, accid, msg.id, "🤖")
        threading.Thread(target=_run, daemon=True).start()
    except BaseException:
        _link_info_threads.release()
        raise
    return True


def _handle_yandex_preview(bot, accid, msg, yandex_url: str):
    """Resolve Yandex preview URL and pass to standard info handler."""
    resolved = _resolve_yandex_preview(yandex_url)
    if resolved:
        _handle_link_info(bot, accid, msg, resolved)
    else:
        _react(bot, accid, msg.id, "❌")
        _send(bot, accid, msg.chat_id, "❌ Could not extract video link from Yandex preview.")


@dc_cli.on(events.NewMessage(is_bot=None))
def on_new_message(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    msg = event.msg
    
    if _is_duplicate_msg(msg.id, "text"):
        return
        
    # 0. Safety checks: ignore info msgs, wrong account, or outbound msgs
    if msg.is_info or accid != dc_accid:
        return

    # Check if outbound using standard self contact ID
    if msg.from_id == DC_CONTACT_ID_SELF:
        return


    text = (msg.text or "").strip()
    if not text:
        return

    # 1. Ignore ALL commands (they are handled by @dc_cli.on(command=...))
    if text.startswith('/'):
        return

    logger.debug(f"Processing potential link in message {msg.id}: {text[:50]}...")
    
    # 2. Auto-detect YouTube links and respond with info
    yt_match = YT_URL_RE.search(text)
    if yt_match:
        if 't=' in text or 'start=' in text:
            url_match = re.search(r'https?://[^\s]+', text)
            video_id = url_match.group(0) if url_match else yt_match.group(0)
        else:
            video_id = yt_match.group(1)
        video_id = video_id.rstrip(")]},;:.")
        logger.info(f"Auto-detected YouTube link in chat {msg.chat_id} from {msg.from_id}: {video_id}")
        _start_link_info(bot, accid, msg, _handle_link_info, (bot, accid, msg, video_id))
        return

    # 2.6. Auto-detect Yandex Video Preview links
    yandex_match = YANDEX_PREVIEW_RE.search(text)
    if yandex_match:
        yandex_url = yandex_match.group(0).rstrip(")]},;:.")
        logger.info(f"Auto-detected Yandex preview link in chat {msg.chat_id} from {msg.from_id}: {yandex_url}")
        _start_link_info(bot, accid, msg, _handle_yandex_preview, (bot, accid, msg, yandex_url))
        return

    # 2.5. Auto-detect other supported links (Vimeo, Twitter, Insta, PeerTube, etc.)
    supported_match = SUPPORTED_URL_RE.search(text)
    if supported_match:
        video_id = supported_match.group(0).rstrip(")]},;:.") # Full URL
        logger.info(f"Auto-detected supported link in chat {msg.chat_id} from {msg.from_id}: {video_id}")
        if _is_instagram_reel(video_id):
            if _is_rate_limited(bot, accid, msg.from_id):
                _notice(bot, accid, msg, f"⏱ Please wait {RATE_LIMIT_SECONDS}s between downloads.")
                return
            _react(bot, accid, msg.id, "🤖")
            t = threading.Thread(target=_run_download, args=(bot, accid, msg, video_id, "video"), daemon=True)
            t.start()
            return

        _start_link_info(bot, accid, msg, _handle_link_info, (bot, accid, msg, video_id))
        return

    # 3. Welcome new users in private chats (never in groups)
    try:
        if _is_private_chat(bot, accid, msg.chat_id) and not database.has_greeted(msg.from_id):
            help_text = _get_help_text(bot, accid, msg.from_id, include_status=False)
            _send(bot, accid, msg.chat_id, help_text)
            database.mark_greeted(msg.from_id)
    except Exception as e:
        logger.error(f"Greeting check error: {e}")


_IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")


def _looks_like_image(data: bytes) -> bool:
    """JPEG, PNG, GIF or WebP by magic bytes: nothing else is saved as a thumbnail or embedded as cover art."""
    if not data:
        return False
    return data.startswith(_IMAGE_MAGIC) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")


def _disk_almost_full() -> bool:
    """Less than 10% free where the bot keeps its data (the limit downloads are refused at)."""
    try:
        usage = shutil.disk_usage(os.path.dirname(THUMB_CACHE_DIR) or ".")
    except OSError:
        return False
    return usage.free / usage.total < 0.10


_thumb_trim_lock = threading.Lock()
_thumb_usage = None  # [bytes, files] as of the last scan plus what was added since


def _trim_thumbnails(added_bytes: int) -> None:
    """Keep the thumbnail directory within its limits. The directory is scanned only on the first
    call and when the running total crosses a limit; a trim then goes down to 80% of it."""
    global _thumb_usage
    with _thumb_trim_lock:
        if _thumb_usage is not None:
            _thumb_usage[0] += added_bytes
            _thumb_usage[1] += 1
            if _thumb_usage[0] <= THUMB_CACHE_MAX_BYTES and _thumb_usage[1] <= THUMB_CACHE_MAX_FILES:
                return
        files, total = [], 0
        for entry in os.scandir(THUMB_CACHE_DIR):
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat()
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, entry.path))
            total += st.st_size
        count = len(files)
        if total > THUMB_CACHE_MAX_BYTES or count > THUMB_CACHE_MAX_FILES:
            files.sort()  # oldest first
            for _mtime, size, path in files:
                if total <= THUMB_CACHE_MAX_BYTES * 0.8 and count <= THUMB_CACHE_MAX_FILES * 0.8:
                    break
                try:
                    os.remove(path)
                except OSError:
                    continue
                total -= size
                count -= 1
        _thumb_usage = [total, count]


# What the bot reads from a link's stored metadata (the listing and the tags of a section)
_INFO_KEEP_KEYS = ("id", "title", "duration", "thumbnail", "webpage_url", "original_url", "extractor",
                   "uploader", "channel", "creator", "artist", "album", "track", "description", "chapters",
                   "release_year", "year", "upload_date", "lyrics", "orig_title", "video_title",
                   "track_number", "total_tracks", "_bot_channel")
_INFO_KEEP_FORMAT_KEYS = ("height", "vcodec", "acodec", "ext", "abr", "filesize", "filesize_approx")


def _info_cache_json(info: dict) -> str | None:
    """The JSON stored in info_cache: only the fields the bot reads; None if it is still too big."""
    slim = {k: info[k] for k in _INFO_KEEP_KEYS if k in info}
    if isinstance(info.get("formats"), list):
        slim["formats"] = [{k: f[k] for k in _INFO_KEEP_FORMAT_KEYS if k in f}
                           for f in info["formats"] if isinstance(f, dict)]
    text = json.dumps(slim)
    return text if len(text) <= INFO_CACHE_MAX_ROW_BYTES else None


def _download_thumbnail(thumbnail_url: str, safe_id: str, upstream: str = None) -> str | None:
    """Download thumbnail image and save to THUMB_CACHE_DIR.

    The URL comes from a page chosen by a chat user, so it goes through the guard (public addresses
    only, checked on every connection and redirect hop), is capped at THUMB_MAX_BYTES and must be an
    image (finding H2). upstream: see _channel_proxy."""
    if not thumbnail_url or not (thumbnail_url.startswith("http://") or thumbnail_url.startswith("https://")):
        return None
    if not is_safe_url(thumbnail_url):
        logger.warning(f"Blocked unsafe thumbnail URL: {thumbnail_url}")
        return None
    if _disk_almost_full():
        return None
    try:
        os.makedirs(THUMB_CACHE_DIR, exist_ok=True)
        persist_thumb = os.path.join(THUMB_CACHE_DIR, f"{safe_id}.jpg")
        data = _http_fetch(thumbnail_url, max_bytes=THUMB_MAX_BYTES, total_timeout=15.0,
                           upstream=(PROXY or "") if upstream is None else upstream,
                           headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'})
        if not _looks_like_image(data):
            logger.warning(f"Thumbnail from {thumbnail_url} is not an image; ignored")
            return None
        with open(persist_thumb, 'wb') as f:
            f.write(data)
        _trim_thumbnails(len(data))
        return persist_thumb
    except Exception as e:
        logger.error(f"Failed to download thumbnail from {thumbnail_url}: {e}")
    return None


def _save_buttons(yts_cmd: str, nav_cmd: str) -> str:
    """The admin's second line of a link's listing: save to Jellyfin (video) and to Navidrome (audio)."""
    parts = []
    if yts_cmd:
        parts.append(f"📼 💾 Save to Jellyfin {yts_cmd}")
    if nav_cmd:
        parts.append(f"💿💾 Save to Navidrome {nav_cmd}")
    return "   ".join(parts)


def _handle_link_info(bot, accid, msg, video_id: str):
    """Fetch video info and reply with download commands (with caching)."""
    if video_id.startswith(("http://", "https://")) and not is_safe_url(video_id):
        logger.warning(f"Blocked unsafe/internal URL in _handle_link_info: {video_id}")
        _react(bot, accid, msg.id, "❌")
        _send(bot, accid, msg.chat_id, "❌ Cannot download internal, local, or private network targets.")
        return

    safe_id = _get_cache_id(video_id)
    # The same link shown again in the same chat within a few minutes goes out as text only: no
    # thumbnail fetch and no attachment for every member to download.
    repeat = _mark_link_shown(msg.chat_id, video_id)
    # 1. Check Cache
    cached = database.get_cached_info(video_id)
    if cached:
        info_json, cached_thumb = cached
        try:
            info = json.loads(info_json)
            # Check if thumb still exists, or re-download if missing
            thumb_path = cached_thumb if cached_thumb and os.path.exists(cached_thumb) else None
            if not thumb_path and info.get("thumbnail") and not repeat:
                thumb_path = _download_thumbnail(info["thumbnail"], safe_id,
                                                 _channel_proxy(info.get("_bot_channel"), video_id))
                if thumb_path:
                    database.set_cached_info(video_id, info_json, thumb_path)
            _display_link_info(bot, accid, msg, video_id, info, None if repeat else thumb_path)
            return
        except Exception as e:
            logger.error(f"Failed to load cached info for {video_id}: {e}")

    # 2. Fetch fresh info
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        info, error, _ = loop.run_until_complete(
            _fetch_video_info_with_fallback(video_id, budget=LINK_INFO_BUDGET, slot_wait=SLOT_WAIT_LINK_INFO))
    finally:
        loop.close()

    if not info:
        # Fast exit for non-video / photo posts: remove reaction without sending error message
        if error and ("there is no video in this post" in error.lower() or "no video in this post" in error.lower()):
            logger.info(f"Ignoring non-video post for {video_id}: {error}")
            _react(bot, accid, msg.id, "")
            return

        if error and ("This video is not available" in error or "Private video" in error):
             _send(bot, accid, msg.chat_id, f"❌ {error}")
        return

    # 3. Handle thumbnail (persist it)
    thumb_path = None if repeat else _download_thumbnail(
        info.get("thumbnail"), safe_id, _channel_proxy(info.get("_bot_channel"), video_id))

    # 4. Save to Cache
    try:
        info_json = _info_cache_json(info)
        if info_json and not _disk_almost_full():
            database.set_cached_info(video_id, info_json, thumb_path or "")
    except Exception as e:
        logger.error(f"Failed to cache info for {video_id}: {e}")

    # 5. Display
    _display_link_info(bot, accid, msg, video_id, info, thumb_path)


def _display_link_info(bot, accid, msg, video_id: str, info: dict, thumb_path: str | None):
    """Helper to format and send the link info message."""
    title = info.get("title", "Unknown")
    try:
        original_duration = int(round(float(info.get("duration") or 0)))
    except (ValueError, TypeError):
        original_duration = 0
    duration = original_duration
    full_url = _extract_video_id(video_id) or video_id
    start_time, end_time = _parse_time_param(full_url)
    chapters = _get_video_chapters(info, lookup_comments=True)  # the one place that may look at the comments
    ch_idx, chapter = _find_chapter(chapters, start_time, end_time)

    # Determine effective duration
    if chapter:
        duration = max(0, chapter["end_time"] - chapter["start_time"])
    elif duration:
        if start_time is not None:
            if end_time is not None:
                duration = max(0, end_time - start_time)
            else:
                duration = max(0, duration - start_time)
        elif end_time is not None:
            duration = max(0, end_time)
        
    dur_str = _format_duration(int(duration)) if duration else "?"

    audio_fmt = "Opus"
    
    # Size estimation
    target_height = 360 if duration > 600 else 480
    video_size_str = "?? MB"
    audio_size_str = "?? MB"
    if duration:
        # Audio format and size estimation
        if duration <= 600:
            # We prefer opus (for YouTube), then m4a (AAC) if available, otherwise check first available format extension
            has_opus = False
            has_m4a = False
            has_mp3 = False
            for f in info.get('formats', []):
                if f.get('vcodec') == 'none':
                    acodec = f.get('acodec') or ''
                    ext = f.get('ext') or ''
                    if 'opus' in acodec:
                        has_opus = True
                    elif 'm4a' in ext or 'aac' in ext:
                        has_m4a = True
                    elif 'mp3' in ext:
                        has_mp3 = True
            
            if has_opus:
                audio_fmt = "Opus"
            elif has_m4a:
                audio_fmt = "M4A"
            elif has_mp3:
                audio_fmt = "MP3"
            else:
                audio_fmt = "Audio"

            # Look for the format we will download: best opus, best m4a, otherwise best audio
            best_opus_f = None
            best_m4a_f = None
            best_any_f = None
            for f in info.get('formats', []):
                if f.get('vcodec') == 'none':
                    acodec = f.get('acodec') or ''
                    ext = f.get('ext') or ''
                    abr = f.get('abr') or 128
                    
                    if 'opus' in acodec:
                        if not best_opus_f or abr > (best_opus_f.get('abr') or 0):
                            best_opus_f = f
                    elif 'm4a' in ext or 'aac' in ext:
                        if not best_m4a_f or abr > (best_m4a_f.get('abr') or 0):
                            best_m4a_f = f
                    if not best_any_f or abr > (best_any_f.get('abr') or 0):
                        best_any_f = f
            
            target_f = best_opus_f or best_m4a_f or best_any_f
            if target_f:
                fs = target_f.get('filesize') or target_f.get('filesize_approx')
                if fs:
                    if original_duration:
                        fs = fs * (duration / original_duration)
                    audio_mb = fs / 1048576
                else:
                    abr = target_f.get('abr') or 128
                    audio_mb = (duration * abr) / 8192
            else:
                audio_mb = (duration * 128) / 8192
        else:
            # For > 10m, we transcode to Opus 64k mono
            audio_fmt = "Opus"
            audio_mb = (duration * 64) / 8192
            
        audio_size_str = f"~{audio_mb:.1f} MB"
        
        # Video estimation
        video_mb = 0
        for f in info.get('formats', []):
            if f.get('height') == target_height and f.get('vcodec') != 'none':
                fs = f.get('filesize') or f.get('filesize_approx')
                if fs:
                    if original_duration:
                        fs = fs * (duration / original_duration)
                    video_mb = fs / 1048576
                    break
        
        if not video_mb:
            # 480p ~0.06 MB/s, 360p ~0.035 MB/s
            rate = 0.035 if target_height == 360 else 0.06
            video_mb = duration * rate
            
        video_size_str = f"~{min(video_mb, float(MAX_FILESIZE_MB)):.1f} MB"

    clean_base = _get_base_video_id(video_id)
    if clean_base.startswith("http://") or clean_base.startswith("https://"):
        short_id = _get_cache_id(clean_base)
        database.add_url_mapping(short_id, clean_base)
    else:
        short_id = clean_base

    video_url = _make_yt_url(clean_base)
    is_audio_only = bool(AUDIO_ONLY_URL_RE.search(video_url))
    # The save buttons (Jellyfin, Navidrome) go on a line of their own, only for the admin in a private 1:1 chat
    save_ok = _is_dc_admin(bot, accid, msg.from_id) and _is_private_chat(bot, accid, msg.chat_id)
    # /yts saves the whole video: no button for a time range or a chapter, none beyond its duration limit
    yts_cmd = (f"/yts_{short_id}" if save_ok and not is_audio_only and start_time is None and end_time is None
               and 0 < (original_duration or duration or 0) <= YTS_MAX_SECONDS else "")

    if chapter:
        track_num = ch_idx + 1
        c_start = int(round(float(chapter["start_time"])))
        c_end = int(round(float(chapter["end_time"])))
        range_label = _format_time_range(c_start, c_end)
        # Long chapters are offered as video in parts (audio stays whole: Opus is small)
        parts = _split_range(c_start, c_end)
        part_idx = _find_video_part(parts, start_time, end_time) or 0
        p_start, p_end = parts[part_idx]
        part_label = f" part {part_idx + 1}/{len(parts)}" if len(parts) > 1 else ""
        vid_cmd = f"/yt_{short_id}_{p_start}_{p_end}"
        aud_cmd = f"/ytm_{short_id}_{c_start}_{c_end}"
        video_btn = f"📼 Track {track_num}{part_label} ({_format_time_range(p_start, p_end)}) {vid_cmd}"
        audio_btn = f"💿 Track {track_num} ({audio_fmt}, {audio_size_str}) {aud_cmd}"
        nav_cmd = f"/ytms_{short_id}_{c_start}_{c_end}" if save_ok else ""
        
        if is_audio_only:
            btn_line = audio_btn
            lines = [
                f"🎵 [Audio: \"{title}\" - Track {track_num}. {chapter['title']} ({dur_str})]({video_url})",
                "",
                btn_line
            ]
        else:
            btn_line = f"{video_btn}   {audio_btn}"
            lines = [
                f"📺 [Video: \"{title}\" - Track {track_num}. {chapter['title']} ({dur_str})]({video_url})",
                "",
                btn_line
            ]
    elif start_time is None and end_time is None and chapters:
        c0 = chapters[0]
        s0 = int(round(float(c0["start_time"])))
        e0 = int(round(float(c0["end_time"])))
        t0 = c0["title"]
        ch_dur = e0 - s0
        c0_size_str = audio_size_str
        if original_duration and ch_dur:
            ch_mb = (ch_dur * 128) / 8192
            c0_size_str = f"~{ch_mb:.1f} MB"
        range_label = _format_time_range(s0, e0)
        parts = _split_range(s0, e0)
        p_start, p_end = parts[0]
        part_label = f" part 1/{len(parts)}" if len(parts) > 1 else ""
        vid_cmd = f"/yt_{short_id}_{p_start}_{p_end}"
        aud_cmd = f"/ytm_{short_id}_{s0}_{e0}"
        video_btn = f"📼 Track 1{part_label} ({_format_time_range(p_start, p_end)}) {vid_cmd}"
        audio_btn = f"💿 Track 1 ({audio_fmt}, {c0_size_str}) {aud_cmd}"
        nav_cmd = f"/ytms_{short_id}_{s0}_{e0}" if save_ok else ""
        total_dur_str = _format_duration(original_duration)

        if is_audio_only:
            btn_line = audio_btn
            lines = [
                f"🎵 [Audio: \"{title}\" ({total_dur_str}, {len(chapters)} tracks)]({video_url})",
                f"Track 1: {t0} ({range_label})",
                "",
                btn_line
            ]
        else:
            btn_line = f"{video_btn}   {audio_btn}"
            lines = [
                f"📺 [Video: \"{title}\" ({total_dur_str}, {len(chapters)} tracks)]({video_url})",
                f"Track 1: {t0} ({range_label})",
                "",
                btn_line
            ]
    else:
        # A time range from the link (?t=34-41, &start=..&end=..) is kept in every
        # command, so the user gets exactly the part they asked for.
        sec_s = int(start_time or 0)
        sec_e = int(end_time) if end_time is not None else original_duration
        has_range = (start_time is not None or end_time is not None) and sec_e > sec_s
        range_suffix = f"_{sec_s}_{sec_e}" if has_range else ""
        aud_cmd = f"/ytm_{short_id}{range_suffix}"
        if has_range and sec_e - sec_s <= 600:
            vid_cmd = f"/yt_{short_id}{range_suffix}"
            video_btn = f"📼 {target_height}p ({_format_time_range(sec_s, sec_e)}, {video_size_str}) {vid_cmd}"
        elif has_range or original_duration > 600:
            # Long range or long video: offer it in 10-minute chunks, the first one now
            chunk_s = sec_s
            chunk_e = int(min(sec_e if has_range else original_duration, chunk_s + 600))
            part_num = (chunk_s // 600) + 1
            range_label = _format_time_range(chunk_s, chunk_e)
            vid_cmd = f"/yt_{short_id}_{chunk_s}_{chunk_e}"
            part_prefix = f"Part {part_num} " if not has_range else ""
            video_btn = f"📼 {part_prefix}({range_label}) {vid_cmd}"
        else:
            vid_cmd = f"/yt_{short_id}"
            can_video = duration <= MAX_DURATION_VIDEO
            video_btn = f"📼 {target_height}p ({video_size_str}) {vid_cmd}" if can_video else f"📼 Too long (> {MAX_DURATION_VIDEO // 60}m)"

        can_audio = duration <= MAX_DURATION_AUDIO
        audio_btn = f"💿 {audio_fmt} ({audio_size_str}) {aud_cmd}" if can_audio else f"💿 Too long (> {MAX_DURATION_AUDIO // 60}m)"
        nav_cmd = f"/ytms_{short_id}{range_suffix}" if save_ok and can_audio else ""
        audio_parts = [] if has_range else _audio_parts(original_duration)
        if audio_parts:
            # Too long to send whole: offer the audio in 10-minute parts, part 1 now
            a_s, a_e = audio_parts[0]
            part_mb = (a_e - a_s) * 128 / 8192
            aud_cmd = f"/ytm_{short_id}_{a_s}_{a_e}"
            audio_btn = f"💿 Part 1/{len(audio_parts)} ({_format_time_range(a_s, a_e)}, {audio_fmt}, ~{part_mb:.1f} MB) {aud_cmd}"
            nav_cmd = f"/ytms_{short_id}_{a_s}_{a_e}" if save_ok else ""
        if has_range:
            dur_str = f"{_format_time_range(sec_s, sec_e)}, {dur_str}"

        if is_audio_only:
            btn_line = audio_btn
            lines = [
                f"🎵 [Audio: \"{title}\" ({dur_str})]({video_url})",
                "",
                btn_line
            ]
        else:
            btn_line = f"{video_btn}   {audio_btn}"
            lines = [
                f"📺 [Video: \"{title}\" ({dur_str})]({video_url})",
                "",
                btn_line
            ]

    save_line = _save_buttons(yts_cmd, nav_cmd)
    if save_line:
        lines.append(save_line)

    sent_id = _send(bot, accid, msg.chat_id, "\n".join(lines), file=thumb_path)
    if sent_id:
        try:
            # a reaction on this message may start these downloads (see "Emoji reactions on a preview")
            cmds = _preview_commands(btn_line)
            database.add_preview(sent_id, cmds.get("video"), cmds.get("audio"))
        except Exception as e:
            logger.warning(f"Could not remember preview {sent_id}: {e}")


_cache_trim_lock = threading.Lock()


def _trim_cache_size() -> None:
    """Delete the oldest cache files while the cache is over CACHE_MAX_SIZE. Runs after every
    download (one listdir of the cache) so the cache cannot sit far over its limit for an hour."""
    if not os.path.exists(CACHE_DIR):
        return
    with _cache_trim_lock:
        files = []
        total_size = 0
        for entry in os.scandir(CACHE_DIR):
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                st = entry.stat()
            except OSError:
                continue
            files.append((entry.path, st.st_mtime, st.st_size))
            total_size += st.st_size
        if total_size <= CACHE_MAX_SIZE:
            return
        files.sort(key=lambda x: x[1])  # oldest first
        for path, mtime, size in files:
            logger.info(f"Cache limit exceeded, removing oldest: {os.path.basename(path)}")
            try:
                os.remove(path)
            except OSError:
                continue
            total_size -= size
            if total_size <= CACHE_MAX_SIZE:
                break


def _clean_cache_once(now: float = None):
    """Perform a single pass of cache and thumbnail cleanup, plus database retention pruning."""
    if now is None:
        now = time.time()

    if os.path.exists(CACHE_DIR):
        for f in os.listdir(CACHE_DIR):
            path = os.path.join(CACHE_DIR, f)
            if not os.path.isfile(path):
                continue
            if now - os.path.getmtime(path) > CACHE_MAX_AGE:
                logger.info(f"Removing old cache file: {f}")
                try:
                    os.remove(path)
                except OSError:
                    pass
        _trim_cache_size()

    # Also clean thumbnails older than CACHE_MAX_AGE
    if os.path.exists(THUMB_CACHE_DIR):
        for f in os.listdir(THUMB_CACHE_DIR):
            path = os.path.join(THUMB_CACHE_DIR, f)
            if os.path.isfile(path) and now - os.path.getmtime(path) > CACHE_MAX_AGE:
                try:
                    os.remove(path)
                except OSError:
                    pass

    # Prune old database records and flush transport statistics
    try:
        database.cleanup_old_records()
        database.cleanup_channel_attempts()  # one DELETE, at most once a day
    except Exception as db_err:
        logger.error(f"Error in DB cleanup: {db_err}")


async def _cache_cleaner_loop():
    """Background task to keep cache within limits (2GB, 24h)."""
    while True:
        try:
            _clean_cache_once()
        except Exception as e:
            logger.error(f"Error in cache cleaner: {e}")
            
        await asyncio.sleep(3600)  # Run once an hour


def _run_background_loop():
    """Run the async background loop for cache cleaning."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.create_task(_cache_cleaner_loop())
    loop.run_forever()


def ensure_configured_account(bot, args) -> None:
    """On `serve` without a configured account, let the core create one on a relay it picks.

    init_transports (core 2.62+) with no QR code probes the core's built-in chatmail relay list,
    configures the fastest one and later adds further relays in the background, so a new bot needs
    no `init` step. An explicit `bot.py init <addr|DCACCOUNT:...>` still works and takes precedence."""
    if getattr(getattr(args, "cmd", None), "__name__", "") != "_serve_cmd":
        return
    accids = [args.account] if getattr(args, "account", None) else bot.rpc.get_all_account_ids()
    if any(bot.rpc.is_configured(a) for a in accids):
        return
    accid = accids[0] if accids else bot.rpc.add_account()
    bot.logger.info("No configured account: creating one on a chatmail relay chosen by the core...")
    try:
        bot.rpc.set_config(accid, "bot", "1")
        bot.rpc.init_transports(accid, None)
        addr = dc_fingerprint.get_self_addr(bot.rpc, accid)
        bot.logger.info(f"Account created: {addr}")
    except Exception as e:
        # serve then exits with "no configured accounts" and the container restart retries
        bot.logger.error(f"Automatic account creation failed: {e}")


@dc_cli.on_init
def on_init(bot, args):
    global dc_bot_instance, dc_accid
    bot.logger.info(f"Initializing Delta Chat YouTube Bot v{VERSION}...")
    ensure_configured_account(bot, args)
    dc_bot_instance = bot
    
    # Ensure cache dir exists
    os.makedirs(CACHE_DIR, exist_ok=True)
    removed = _clean_leftover_temp_dirs()
    if removed:
        bot.logger.info(f"Removed {removed} leftover temp download directories from a previous run.")
    
    # Start background loop thread
    bg_thread = threading.Thread(target=_run_background_loop, daemon=True)
    bg_thread.start()

    for accid in bot.rpc.get_all_account_ids():
        global dc_accid
        dc_accid = accid
        logger.info(f"Initialized with accid {accid}")
        bot_name = os.environ.get("DISPLAY_NAME")
        if not bot_name and os.path.exists("/data/options.json"):
            try:
                with open("/data/options.json", "r", encoding="utf-8") as f:
                    opts = json.load(f)
                    bot_name = opts.get("display_name", "").strip()
            except Exception:
                pass
        if not bot_name:
            bot_name = "YT Bot"
        bot.rpc.set_config(accid, "displayname", bot_name)

        status_text = os.environ.get("STATUS_TEXT")
        if not status_text and os.path.exists("/data/options.json"):
            try:
                with open("/data/options.json", "r", encoding="utf-8") as f:
                    opts = json.load(f)
                    status_text = opts.get("status_text", "").strip()
            except Exception:
                pass
        if not status_text:
            status_text = "I download YouTube videos and audio. Send /help for commands."
        bot.rpc.set_config(accid, "selfstatus", status_text)
        bot.rpc.set_config(accid, "delete_device_after", "3600")
        try:
            bot.rpc.set_config(accid, "download_limit", str(DOWNLOAD_LIMIT))
            bot.logger.info("Configured auto-download limit (64 KB) in on_init.")
        except Exception as e:
            bot.logger.warning(f"Could not configure storage optimization in on_init: {e}")
        try:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            for icon_name in ["icon.png", os.path.join("data", "icon.png")]:
                icon_path = os.path.join(base_dir, icon_name)
                if os.path.exists(icon_path):
                    bot.rpc.set_config(accid, "selfavatar", icon_path)
                    break
        except Exception as e:
            bot.logger.warning(f"Could not set avatar: {e}")


def _clean_leftover_temp_dirs() -> int:
    """Remove download directories a crash (OOM kill, restart) left in the temp directory: the
    container keeps its writable layer across restarts (finding L4)."""
    removed = 0
    tmp = tempfile.gettempdir()
    for prefix in ("ytbot_", "ytms_", "yts_"):
        for path in glob.glob(os.path.join(glob.escape(tmp), prefix + "*")):
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.unlink(path)
                removed += 1
            except OSError:
                pass
    return removed


def _check_cookies_on_startup(bot):
    """Check YouTube and Yandex Music accounts and configuration on startup."""
    # Check YouTube status
    yt_ok, yt_msg = _cached_status("youtube", _check_youtube_status)
    yt_icon = "✅" if yt_ok else "ℹ️" if ("guest" in yt_msg.lower() or "not configured" in yt_msg.lower()) else "⚠️"
    bot.logger.info(f"YouTube Status: {yt_icon} {yt_msg}")
    print(f"YouTube Status: {yt_icon} {yt_msg}")

    # Check Yandex Music status
    ym_ok, ym_msg = _cached_status("yandex", _check_yandex_status)
    ym_icon = "✅" if ym_ok else "ℹ️" if ("guest" in ym_msg.lower() or "not configured" in ym_msg.lower()) else "⚠️"
    bot.logger.info(f"Yandex Music Status: {ym_icon} {ym_msg}")
    print(f"Yandex Music Status: {ym_icon} {ym_msg}")


OTHER_BOT_CACHE_SECONDS = 3600
OTHER_BOT_SCAN_LIMIT = 200      # members looked at per scan (once per hour per group); further members are not looked at
_other_bot_cache: dict[tuple[int, int], tuple[float, bool]] = {}
_other_bot_lock = threading.Lock()
other_bot_scans = {"scans": 0, "get_contact_calls": 0}  # used by the tests and the load numbers


def _chat_has_other_bot(bot, accid, chat_id) -> bool:
    """Is another bot in this group? Answered from a one-hour cache; a scan asks for at most
    OTHER_BOT_SCAN_LIMIT members (finding L2: it used to be one RPC per member for every /stats)."""
    key = (accid, chat_id)
    now = time.monotonic()
    with _other_bot_lock:
        hit = _other_bot_cache.get(key)
        if hit and now - hit[0] < OTHER_BOT_CACHE_SECONDS:
            return hit[1]
    other_bot_scans["scans"] += 1
    contacts = bot.rpc.get_chat_contacts(accid, chat_id)
    bot_count = 0
    for contact_id in list(contacts)[:OTHER_BOT_SCAN_LIMIT]:
        if contact_id == 1:
            bot_count += 1
            continue
        other_bot_scans["get_contact_calls"] += 1
        c = bot.rpc.get_contact(accid, contact_id)
        if getattr(c, "is_bot", False):
            bot_count += 1
            if bot_count > 1:
                break
    result = bot_count > 1
    with _other_bot_lock:
        if len(_other_bot_cache) > 500:
            _other_bot_cache.clear()
        _other_bot_cache[key] = (now, result)
    return result


def setup_custom_command_parser(bot, allowed_prefixes):
    original_parse_command = bot._parse_command

    def custom_parse_command(accid: int, event) -> None:
        text = event.msg.text
        if not text:
            original_parse_command(accid, event)
            return

        parts = text.split(maxsplit=1)
        cmd = parts[0]
        
        if "@" in cmd:
            cmd_name, suffix = cmd.split("@", 1)
            suffix_lower = suffix.lower()
            
            if suffix_lower:
                try:
                    self_address = bot.rpc.get_contact(accid, 1).address.lower()
                except Exception:
                    self_address = ""
                
                matched = False
                for p in allowed_prefixes:
                    if suffix_lower.startswith(p.lower()) or p.lower().startswith(suffix_lower):
                        matched = True
                        break
                if not matched and self_address and suffix_lower == self_address:
                    matched = True
                
                if matched:
                    new_text = cmd_name
                    if len(parts) > 1:
                        new_text += " " + parts[1]
                    
                    original_text = event.msg.text
                    event.msg["text"] = new_text
                    try:
                        original_parse_command(accid, event)
                    finally:
                        event.msg["text"] = original_text
                else:
                    event.command = ""
                    event.payload = ""
            else:
                original_parse_command(accid, event)
        else:
            original_parse_command(accid, event)
            
            # /help is not suppressed: plain /help in a group is answered privately (see help_command)
            if event.command == "/stats":
                try:
                    chat = bot.rpc.get_chat(accid, event.msg.chat_id)
                    is_group = getattr(chat, "chat_type", "Single") != "Single"
                except Exception:
                    is_group = False
                
                if is_group:
                    try:
                        if _chat_has_other_bot(bot, accid, event.msg.chat_id):
                            event.command = ""
                            event.payload = ""
                    except Exception:
                        pass

    bot._parse_command = custom_parse_command


@dc_cli.on_start
def on_start(bot, _args):
    global dc_bot_instance, dc_accid
    setup_custom_command_parser(bot, ["yt"])
    dc_bot_instance = bot
    bot.logger.info(f"Starting Delta Chat YouTube Bot v{VERSION}...")
    print(f"\n🤖 Delta Chat YouTube Bot v{VERSION}")
    accounts = bot.rpc.get_all_account_ids()
    if accounts:
        dc_accid = accounts[0]
        try:
            bot.rpc.set_config(dc_accid, "download_limit", str(DOWNLOAD_LIMIT))
            bot.rpc.set_config(dc_accid, "delete_device_after", "3600")
            bot.logger.info("Successfully set auto-download limit to 64 KB and delete_device_after to 1 hour to optimize storage.")
        except Exception as e:
            bot.logger.error(f"Failed to set storage optimization settings in on_start: {e}")
            
        # Check cookies asynchronously on startup
        threading.Thread(target=_check_cookies_on_startup, args=(bot,), daemon=True).start()

        # Check Navidrome status asynchronously on startup
        def _check_navidrome_on_startup():
            nav_ok, nav_msg = _cached_status("navidrome", _check_navidrome_status)
            icon = "✅" if nav_ok else "⚠️"
            logger.info(f"Navidrome Status: {icon} {nav_msg}")
            print(f"Navidrome Status: {icon} {nav_msg}")
            jf_ok, jf_msg = _cached_status("jellyfin", _check_jellyfin_status)
            logger.info(f"Jellyfin Status: {'✅' if jf_ok else '⚠️'} {jf_msg}")

        threading.Thread(target=_check_navidrome_on_startup, daemon=True).start()

        def _clean_yts_on_startup():
            media_dir = _get_jellyfin_config()[2]
            if os.path.isdir(media_dir):
                n = _clean_yts_leftovers(media_dir)
                if n:
                    logger.info(f"Removed {n} unfinished /yts file(s) from {media_dir}")

        threading.Thread(target=_clean_yts_on_startup, daemon=True).start()

        allowed_bots_env = os.environ.get("ALLOWED_BOT_EMAILS", "")
        allowed_bots = [e.strip().lower() for e in allowed_bots_env.split(",") if e.strip()]
        if allowed_bots:
            logger.info(f"Whitelisted bot emails: {', '.join(allowed_bots)}")
        else:
            logger.info("No whitelisted bot emails configured (other bots will be ignored).")
        
        # Show configured admin and transports
        admin_email = database.get_config("admin_dc_email")
        admin_fp = database.get_admin_fingerprint()
        if admin_email:
            fp_suffix = f" ({admin_fp[-8:].upper()})" if admin_fp else ""
            print(f"Bot Administrator: {admin_email}{fp_suffix}")
            
        try:
            transports = bot.rpc.list_transports(dc_accid)
            print("\n" + "=" * 50)
            print("Configured Bot Transports (Relays):")
            for t in transports:
                a = t.get('addr', '') if isinstance(t, dict) else getattr(t, 'addr', '')
                print(f" - {a}")
        except Exception:
            pass

        try:
            import io
            try:
                import qrcode
            except ImportError:
                qrcode = None

            qrdata = bot.rpc.get_chat_securejoin_qr_code(dc_accid, None)
            print("\nTo add this bot, scan the QR code or copy the link:\n")
            if qrcode:
                qr = qrcode.QRCode(version=1, box_size=1, border=2)
                qr.add_data(qrdata)
                qr.make(fit=True)
                f = io.StringIO()
                qr.print_ascii(out=f)
                print(f.getvalue())
            print(qrdata)
            print("\n" + "=" * 50 + "\n")
        except Exception as e:
            bot.logger.error(f"Failed to generate QR code: {e}")


if __name__ == "__main__":
    import sys
    
    # Handle 'init transport' CLI command
    if len(sys.argv) > 2 and sys.argv[1] == "init" and sys.argv[2] == "transport":
        if len(sys.argv) < 5:
            print("Usage: python bot.py init transport <email> <password>")
            sys.exit(1)
            
        addr, password = sys.argv[3], sys.argv[4]
        
        # We need to manually initialize RPC to add transport without starting the bot
        from deltachat2 import Rpc, IOTransport
        from appdirs import user_config_dir
        
        config_dir = user_config_dir("ytbot")
        accounts_dir = os.path.join(config_dir, "accounts")
        
        try:
            with IOTransport(accounts_dir=accounts_dir) as trans:
                rpc = Rpc(trans)
                accids = rpc.get_all_account_ids()
                if not accids:
                    print("Error: No accounts configured. Run 'python bot.py init addr password' first.")
                    sys.exit(1)
                    
                rpc.add_or_update_transport(accids[0], {"addr": addr, "password": password})
                print(f"Success: Backup transport {addr} added.")
        except Exception as e:
            print(f"Error adding transport: {e}")
            sys.exit(1)
        sys.exit(0)

    if len(sys.argv) == 1:
        sys.argv.append("serve")
    dc_cli.start()
