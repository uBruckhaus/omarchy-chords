"""YouTube audio download in pure Python (port of ``youtube.rs``): our own
minimal Innertube ``player`` request with clients that need neither YouTube's
player JavaScript nor a PO token, then a bounded, HTTPS-only, ranged download
of the audio-only m4a/AAC stream into ``dest_dir/audio.m4a``; plus the
Innertube search used for suggested videos.

Clients (state 2026-11-27, same as yt-dlp's JS-less defaults):
1. ``IOS_PRODUCER`` (no visitor data needed),
2. ``VISIONOS`` (needs a visitor-data id from the YouTube Music home page).

Network goes only to youtube.com / *.youtube.com / *.googlevideo.com over
HTTPS (``ssl.create_default_context()``); redirects elsewhere are refused.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import ssl
import threading
import urllib.parse
from dataclasses import dataclass

from . import fsutil
from .decode import DEFAULT_MAX_SECONDS, MAX_SECONDS
from .protocol import BAD_REQUEST, CANCELLED, INTERNAL, IO, NETWORK, TOO_LONG, YOUTUBE_UNAVAILABLE, EngineError

MAX_BYTES = 250 * 1024 * 1024
#: Range size per request (players fetch ~1 MB pieces too).
CHUNK = 1024 * 1024
API_TIMEOUT = 30.0
CONNECT_TIMEOUT = 15.0
CHUNK_TIMEOUT = 60.0
SEARCH_TIMEOUT = 15.0
#: Largest API / home page answer we read.
MAX_API_BYTES = 8 * 1024 * 1024
AUDIO_FILE = "audio.m4a"
MAX_REDIRECTS = 5

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _valid_id(s) -> bool:
    return isinstance(s, str) and bool(_ID_RE.match(s))


def video_id(url: str) -> str:
    """The 11-character video id from a YouTube watch / shorts / youtu.be /
    embed / live URL. Only ``https://`` is accepted."""
    if not isinstance(url, str):
        raise EngineError(BAD_REQUEST, "not a valid URL")
    s = url.strip()
    try:
        u = urllib.parse.urlsplit(s)
    except ValueError:
        raise EngineError(BAD_REQUEST, "not a valid URL") from None
    if not u.scheme or any(c.isspace() for c in s):
        raise EngineError(BAD_REQUEST, "not a valid URL")
    if u.scheme.lower() != "https":
        raise EngineError(BAD_REQUEST, "only https:// YouTube links are accepted")
    host = (u.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    segs = [x for x in u.path.split("/") if x]
    vid = None
    if host == "youtu.be":
        vid = urllib.parse.unquote(segs[0]) if segs else None
    elif host in ("youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com"):
        first = segs[0] if segs else None
        if first == "watch":
            for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True):
                if k == "v":
                    vid = v
                    break
        elif first in ("shorts", "embed", "live", "v"):
            vid = urllib.parse.unquote(segs[1]) if len(segs) > 1 else None
    else:
        raise EngineError(BAD_REQUEST, "not a YouTube link")
    if vid is not None and _valid_id(vid):
        return vid
    raise EngineError(BAD_REQUEST, "no video id in the YouTube link")


def allowed_url(url: str) -> bool:
    """Hosts the engine may talk to."""
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if u.scheme != "https":
        return False
    h = (u.hostname or "").lower()
    return h == "youtube.com" or h.endswith(".youtube.com") or h.endswith(".googlevideo.com")


@dataclass(frozen=True)
class Client:
    name: str
    number: str
    version: str
    user_agent: str
    device_make: str
    device_model: str
    os_name: str
    os_version: str
    needs_visitor: bool


CLIENTS = (
    Client("IOS_PRODUCER", "92", "0.147.945",
           "com.google.ios.youtubeproducer/0.147.945 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)",
           "Apple", "iPhone16,2", "iPhone", "18.3.2.22D82", False),
    Client("VISIONOS", "101", "1.02",
           "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 (KHTML, like Gecko) "
           "Version/26.0 Safari/605.1.15",
           "Apple", "RealityDevice17,1", "visionOS", "26.5.23O471", True),
)

SEARCH_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
             "Chrome/131.0.0.0 Safari/537.36")


@dataclass
class Fmt:
    itag: int
    url: str | None
    mime: str
    bitrate: int
    size: int
    default_track: bool
    drm: bool


@dataclass
class PlayerInfo:
    title: str | None
    length: float
    live: bool
    formats: list


def unavailable(msg: str) -> EngineError:
    return EngineError(YOUTUBE_UNAVAILABLE, msg)


def _u64(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _str(v):
    return v if isinstance(v, str) else None


def _obj(v) -> dict:
    return v if isinstance(v, dict) else {}


def parse_player(v) -> PlayerInfo:
    """Parse an Innertube player response."""
    v = _obj(v)
    ps = _obj(v.get("playabilityStatus"))
    status = _str(ps.get("status")) or ""
    if status != "OK":
        reason = _str(ps.get("reason")) or "no reason given"
        raise unavailable(f"YouTube says {status}: {reason}")
    vd = _obj(v.get("videoDetails"))
    try:
        length = float(vd.get("lengthSeconds")) if isinstance(vd.get("lengthSeconds"), str) else 0.0
    except ValueError:
        length = 0.0
    if length != length:
        length = 0.0
    live = vd.get("isLive") is True
    formats = []
    adaptive = _obj(v.get("streamingData")).get("adaptiveFormats")
    if isinstance(adaptive, list):
        for f in adaptive:
            f = _obj(f)
            cl = f.get("contentLength")
            try:
                size = int(cl) if isinstance(cl, str) and cl.isdigit() else 0
            except ValueError:
                size = 0
            at = _obj(f.get("audioTrack"))
            default = at.get("audioIsDefault")
            formats.append(Fmt(
                itag=_u64(f.get("itag")),
                url=_str(f.get("url")),
                mime=_str(f.get("mimeType")) or "",
                bitrate=_u64(f.get("bitrate")),
                size=size,
                default_track=default if isinstance(default, bool) else True,
                drm=f.get("drmFamilies") is not None,
            ))
    return PlayerInfo(_str(vd.get("title")), length, live, formats)


def select_stream(formats) -> Fmt:
    """Best audio-only AAC/MP4 stream with a direct URL, no DRM, default track."""
    usable = [f for f in formats
              if f.mime.startswith("audio/mp4") and "mp4a" in f.mime
              and f.url is not None and not f.drm and f.default_track]
    if not usable:
        raise unavailable("no m4a/AAC audio stream offered")
    small = [f for f in usable if f.size <= MAX_BYTES]
    if not small:
        raise EngineError(TOO_LONG, "audio is larger than 250 MB")
    best = small[0]
    for f in small[1:]:
        if f.bitrate >= best.bitrate:  # max_by_key keeps the last maximum
            best = f
    return best


@dataclass
class Downloaded:
    path: str
    title: str | None
    #: True when an existing ``audio.m4a`` was reused (no network).
    reused: bool


@dataclass
class SearchVideo:
    id: str
    title: str
    channel: str
    duration_text: str
    duration_seconds: int
    url: str

    def to_json(self) -> dict:
        return {"id": self.id, "title": self.title, "channel": self.channel,
                "duration_text": self.duration_text, "duration_seconds": self.duration_seconds,
                "url": self.url}


def parse_duration_text(s: str):
    parts = s.strip().split(":")
    nums = []
    for p in parts:
        if not p.isdigit() or not p.isascii():
            return None
        nums.append(int(p))
    if len(nums) == 2 and nums[1] < 60:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3 and nums[1] < 60 and nums[2] < 60:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return None


def runs_text(v) -> str:
    v = _obj(v)
    if isinstance(v.get("simpleText"), str):
        return v["simpleText"].strip()
    runs = v.get("runs")
    if isinstance(runs, list):
        return "".join(r["text"] for r in runs if isinstance(r, dict) and isinstance(r.get("text"), str)).strip()
    return ""


def parse_search_results(v, limit: int, max_seconds: int) -> list:
    """Playable videos from an Innertube ``/youtubei/v1/search`` payload. Skips
    live streams (no duration), Shorts (< 45 s), duplicates and videos over
    ``max_seconds``."""
    limit = min(max(limit, 1), 12)
    seen: set = set()
    out: list = []

    def walk(node, depth):
        if len(out) >= limit or depth > 200:
            return
        if isinstance(node, dict):
            vr = node.get("videoRenderer")
            if isinstance(vr, dict):
                vid = vr.get("videoId")
                if _valid_id(vid) and vid not in seen:
                    title = runs_text(vr.get("title")) if "title" in vr else ""
                    owner = vr.get("ownerText") if "ownerText" in vr else vr.get("longBylineText")
                    channel = runs_text(owner) if owner is not None else ""
                    duration_text = runs_text(vr.get("lengthText")) if "lengthText" in vr else ""
                    secs = parse_duration_text(duration_text) if title else None
                    if title and secs is not None and 45 <= secs <= max_seconds:
                        seen.add(vid)
                        out.append(SearchVideo(vid, title, channel, duration_text, secs,
                                               f"https://www.youtube.com/watch?v={vid}"))
                        if len(out) >= limit:
                            return
            # serde_json's map is sorted by key: walk in the same order.
            for k in sorted(node):
                walk(node[k], depth + 1)
                if len(out) >= limit:
                    return
        elif isinstance(node, list):
            for val in node:
                walk(val, depth + 1)
                if len(out) >= limit:
                    return

    walk(v, 0)
    return out


def valid_visitor(v: str) -> bool:
    return 0 < len(v) < 200 and all(c.isascii() and (c.isalnum() or c in "_-%=") for c in v)


def find_visitor_data(html: str):
    key = '"visitorData":"'
    i = html.find(key)
    if i < 0:
        return None
    i += len(key)
    end = html.find('"', i)
    if end < 0:
        return None
    v = html[i:end]
    return v if valid_visitor(v) else None


def player_status_error(status: int) -> EngineError:
    """A refused player request (4xx) lets the next client try; 5xx is a network problem."""
    if 400 <= status < 500:
        return unavailable(f"YouTube API refused this client: HTTP {status}")
    return EngineError(NETWORK, f"YouTube API: HTTP {status}")


def body_cap(status: int, start: int) -> int:
    """Largest body we read for one answer: a whole file (HTTP 200 on the first
    request) may be up to the 250 MB limit, a range at most two chunks."""
    return MAX_BYTES + 1 if status == 200 and start == 0 else CHUNK * 2


class Streamed:
    """A body that ``get`` already wrote out itself (an HTTP 200 whole-file
    answer streams straight into the ``.part`` file): only its length."""

    __slots__ = ("n",)

    def __init__(self, n: int):
        self.n = n

    def __len__(self) -> int:
        return self.n


def net_err(e) -> EngineError:
    return EngineError(NETWORK, f"network error: {e}")


# ---------------------------------------------------------------- HTTP

class _Response:
    def __init__(self, status: int, headers: list, conn, resp):
        self.status = status
        self.headers = headers  # list of (name lower, value)
        self._conn = conn
        self._resp = resp

    def header_all(self, name: str) -> list:
        n = name.lower()
        return [v for k, v in self.headers if k == n]

    def read_capped(self, cap: int, cancel: threading.Event | None = None, sink=None) -> bytes:
        """Read the body, at most ``cap`` bytes (``network`` error above that).
        With ``sink`` the pieces go there instead of being returned."""
        out = bytearray()
        total = 0
        try:
            cl = self._resp.getheader("Content-Length")
            if cl is not None and cl.strip().isdigit() and int(cl) > cap:
                raise EngineError(NETWORK, "answer too large")
            while True:
                if cancel is not None and cancel.is_set():
                    raise EngineError(CANCELLED, "cancelled")
                piece = self._resp.read1(65536) if hasattr(self._resp, "read1") else self._resp.read(65536)
                if not piece:
                    break
                total += len(piece)
                if total > cap:
                    raise EngineError(NETWORK, "answer too large")
                if sink is not None:
                    sink(piece)
                else:
                    out += piece
        except EngineError:
            raise
        except (OSError, http.client.HTTPException, ValueError) as e:
            if cancel is not None and cancel.is_set():
                raise EngineError(CANCELLED, "cancelled") from None
            raise net_err(e) from None
        finally:
            self.close()
        return bytes(out)

    def close(self):
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass


class Http:
    """A tiny HTTPS client: fixed user agent, only allowed hosts, manual
    redirects (max 5, never to another host), connect and read timeouts, and
    a cancel that closes the socket at once."""

    def __init__(self, user_agent: str, cancel: threading.Event | None = None):
        self.user_agent = user_agent
        self.cancel = cancel
        self.ctx = ssl.create_default_context()

    def request(self, method: str, url: str, headers: dict | None = None, body: bytes | None = None,
                timeout: float = CHUNK_TIMEOUT) -> _Response:
        for _ in range(MAX_REDIRECTS + 1):
            if not allowed_url(url):
                raise net_err(f"refusing {urllib.parse.urlsplit(url).hostname or 'that address'}")
            resp = self._once(method, url, headers, body, timeout)
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp._resp.getheader("Location")
                resp.close()
                if not loc:
                    return resp
                nxt = urllib.parse.urljoin(url, loc)
                if not allowed_url(nxt):
                    # Like reqwest's Policy::stop: the 3xx answer itself is returned.
                    return resp
                if resp.status == 303 or (resp.status in (301, 302) and method == "POST"):
                    method, body = "GET", None
                url = nxt
                continue
            return resp
        raise net_err("too many redirects")

    def _once(self, method, url, headers, body, timeout) -> _Response:
        u = urllib.parse.urlsplit(url)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        if self.cancel is not None and self.cancel.is_set():
            raise EngineError(CANCELLED, "cancelled")
        conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=CONNECT_TIMEOUT, context=self.ctx)
        watch = _CancelWatch(self.cancel, conn)
        try:
            conn.connect()
            conn.sock.settimeout(timeout)
            h = {"User-Agent": self.user_agent, "Accept-Encoding": "identity"}
            if headers:
                h.update(headers)
            conn.request(method, path, body=body, headers=h)
            r = conn.getresponse()
        except (OSError, http.client.HTTPException, ValueError) as e:
            watch.done()
            conn.close()
            if self.cancel is not None and self.cancel.is_set():
                raise EngineError(CANCELLED, "cancelled") from None
            raise net_err(e) from None
        resp = _Response(r.status, [(k.lower(), v) for k, v in r.getheaders()], conn, r)
        orig_close = resp.close

        def close():
            watch.done()
            orig_close()

        resp.close = close
        return resp


class _CancelWatch:
    """Closes the connection's socket when ``cancel`` is set, so a blocking
    read ends at once."""

    def __init__(self, cancel: threading.Event | None, conn):
        self._done = threading.Event()
        if cancel is None:
            return
        self._cancel = cancel
        self._conn = conn
        threading.Thread(target=self._run, name="yt-cancel", daemon=True).start()

    def _run(self):
        while not self._done.wait(0.05):
            if self._cancel.is_set():
                sock = getattr(self._conn, "sock", None)
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                return

    def done(self):
        self._done.set()


# ---------------------------------------------------------------- search

def search(query: str, limit: int, max_seconds: float) -> list:
    """Search YouTube via the Innertube HTTPS API for importable videos."""
    q = (query or "").strip()
    if not q:
        raise EngineError(BAD_REQUEST, "search query must not be empty")
    if len(q) > 200:
        raise EngineError(BAD_REQUEST, "search query is too long")
    cap_secs = int(min(max(max_seconds, 60.0), MAX_SECONDS))
    limit = min(max(limit, 1), 12)
    http_ = Http(SEARCH_UA)
    body = json.dumps({
        "context": {"client": {"clientName": "WEB", "clientVersion": "2.20261101.00.00", "hl": "en", "gl": "US"}},
        "query": q,
    }).encode()
    resp = http_.request("POST", "https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
                         {"Content-Type": "application/json", "Origin": "https://www.youtube.com"},
                         body, timeout=SEARCH_TIMEOUT)
    if resp.status != 200:
        resp.close()
        raise EngineError(NETWORK, f"YouTube search HTTP {resp.status}")
    raw = resp.read_capped(MAX_API_BYTES)
    try:
        v = json.loads(raw)
    except (ValueError, RecursionError) as e:
        raise EngineError(NETWORK, f"YouTube search JSON: {e}") from None
    return parse_search_results(v, limit, cap_secs)


# ---------------------------------------------------------------- download

def download(url: str, dest_dir: str, cancel: threading.Event, progress) -> Downloaded:
    """Download using :data:`DEFAULT_MAX_SECONDS` (30 minutes)."""
    return download_with_limit(url, dest_dir, DEFAULT_MAX_SECONDS, cancel, progress)


def download_with_limit(url: str, dest_dir: str, max_seconds: float, cancel: threading.Event,
                        progress, clients=CLIENTS) -> Downloaded:
    """Download the audio of a YouTube video to ``dest_dir/audio.m4a`` up to
    ``max_seconds`` (clamped to 60…:data:`MAX_SECONDS`); an existing regular,
    non-empty ``audio.m4a`` is reused offline. Blocking; a ``cancel`` answers at
    once (a stuck DNS lookup is left behind on its own thread)."""
    limit = min(max(max_seconds, 60.0), MAX_SECONDS)
    vid = video_id(url)
    dest_dir = fsutil.clean_dir(dest_dir)
    fsutil.ensure_real_dir(dest_dir)
    path = os.path.join(dest_dir, AUDIO_FILE)
    if fsutil.is_regular_nonempty(path):
        progress(1.0)
        return Downloaded(path, None, True)
    if cancel.is_set():
        raise EngineError(CANCELLED, "cancelled")
    box: dict = {}
    temp: list = []

    def guarded_progress(f):
        if not cancel.is_set():
            progress(f)

    def work():
        try:
            box["ok"] = fetch(vid, path, limit, cancel, guarded_progress, temp, clients)
        except EngineError as e:
            box["err"] = e
        except Exception as e:  # noqa: BLE001
            box["err"] = EngineError(INTERNAL, f"internal error in the download: {e}")
        finally:
            if "ok" not in box:
                for t in list(temp):
                    fsutil.discard(t)

    th = threading.Thread(target=work, name="yt-download", daemon=True)
    th.start()
    while th.is_alive():
        th.join(0.05)
        if cancel.is_set() and th.is_alive():
            # Do not wait for a hanging lookup after a cancel.
            raise EngineError(CANCELLED, "cancelled")
    if "err" in box:
        raise box["err"]
    return box["ok"]


def player_request(http_: Http, c: Client, vid: str, visitor: str | None) -> PlayerInfo:
    client = {
        "clientName": c.name, "clientVersion": c.version, "userAgent": c.user_agent,
        "deviceMake": c.device_make, "deviceModel": c.device_model,
        "osName": c.os_name, "osVersion": c.os_version, "hl": "en", "gl": "US",
    }
    if visitor:
        client["visitorData"] = visitor
    body = json.dumps({"context": {"client": client}, "videoId": vid,
                       "contentCheckOk": True, "racyCheckOk": True}).encode()
    headers = {"Content-Type": "application/json", "X-YouTube-Client-Name": c.number,
               "X-YouTube-Client-Version": c.version}
    if visitor:
        headers["X-Goog-Visitor-Id"] = visitor
    resp = http_.request("POST", "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
                         headers, body, timeout=API_TIMEOUT)
    if not (200 <= resp.status < 300):
        resp.close()
        raise player_status_error(resp.status)
    raw = resp.read_capped(MAX_API_BYTES, http_.cancel)
    try:
        v = json.loads(raw)
    except (ValueError, RecursionError):
        raise net_err("YouTube API answer is not JSON") from None
    return parse_player(v)


def visitor_data(http_: Http) -> str:
    """Visitor-data id from the YouTube Music home page."""
    resp = http_.request("GET", "https://music.youtube.com/", {"Cookie": "SOCS=CAISAiAD"}, timeout=API_TIMEOUT)
    if not (200 <= resp.status < 300):
        # Also a refused redirect: Http.request returns that 3xx already closed.
        resp.close()
        raise unavailable(f"YouTube page HTTP {resp.status}")
    for c in resp.header_all("set-cookie"):
        if c.startswith("__Secure-YEC="):
            v = c[len("__Secure-YEC="):].split(";", 1)[0]
            if valid_visitor(v):
                resp.close()
                return v
    html = resp.read_capped(MAX_API_BYTES, http_.cancel)
    v = find_visitor_data(html.decode("utf-8", "replace"))
    if v is None:
        raise unavailable("no visitor data on the YouTube page")
    return v


def fetch(vid: str, path: str, max_seconds: float, cancel: threading.Event, progress, temp: list,
          clients=CLIENTS) -> Downloaded:
    progress(0.0)
    problems: list = []
    for c in clients:
        http_ = Http(c.user_agent, cancel)
        visitor = None
        if c.needs_visitor:
            try:
                visitor = visitor_data(http_)
            except EngineError as e:
                if e.code == CANCELLED:
                    raise
                problems.append(f"{c.name}: {e.message}")
                continue
        try:
            info = player_request(http_, c, vid, visitor)
        except EngineError as e:
            if e.code == YOUTUBE_UNAVAILABLE:
                problems.append(f"{c.name}: {e.message}")
                continue
            raise
        if info.live:
            raise EngineError(YOUTUBE_UNAVAILABLE, "live streams are not supported")
        if info.length > max_seconds:
            mins = int(max_seconds / 60.0 + 0.5)
            raise EngineError(TOO_LONG, f"video is longer than {mins} minutes")
        try:
            stream = select_stream(info.formats)
        except EngineError as e:
            if e.code == YOUTUBE_UNAVAILABLE:
                problems.append(f"{c.name}: {e.message}")
                continue
            raise
        surl = stream.url or ""
        if not allowed_url(surl):
            raise EngineError(NETWORK, "stream URL is not an https googlevideo.com address")
        fd, tmp = fsutil.create_temp(path)
        temp.append(tmp)

        def write(b, fd=fd):
            try:
                fsutil.write_all(fd, b)
            except OSError as e:
                raise EngineError(IO, f"write error: {e.strerror or e}") from None

        def get(start, end, surl=surl, http_=http_, write=write, total=stream.size):
            resp = http_.request("GET", surl, {"Range": f"bytes={start}-{end}"}, timeout=CHUNK_TIMEOUT)
            st = resp.status
            if st == 200 and start == 0:
                return st, stream_whole(resp, write, cancel, progress, total)
            if st in (200, 206):
                return st, resp.read_capped(body_cap(st, start), cancel)
            resp.close()
            return st, b""

        refused = None
        try:
            try:
                fetch_ranges(stream.size, get, write, cancel, progress)
            except EngineError as e:
                if e.code != YOUTUBE_UNAVAILABLE:
                    raise
                refused = e
            else:
                try:
                    os.fsync(fd)
                except OSError:
                    pass
        finally:
            os.close(fd)  # on every path, also an unexpected exception
        if refused is not None:
            fsutil.discard(tmp)
            temp.remove(tmp)
            problems.append(f"{c.name}: {refused.message}")
            continue
        if cancel.is_set():
            raise EngineError(CANCELLED, "cancelled")
        fsutil.commit(tmp, path)
        temp.remove(tmp)
        progress(1.0)
        return Downloaded(path, info.title, False)
    raise EngineError(YOUTUBE_UNAVAILABLE,
                      f"no YouTube client could get the audio ({'; '.join(problems)})")


def stream_whole(resp, write, cancel: threading.Event | None, progress, total: int) -> Streamed:
    """An HTTP 200 answer to the first range request is the whole file: write
    it out piece by piece (never 250 MB in RAM) with progress on the way."""
    if total <= 0:
        cl = resp._resp.getheader("Content-Length") if resp._resp is not None else None
        total = int(cl) if cl is not None and cl.strip().isdigit() else 0
    if total > MAX_BYTES:
        resp.close()
        raise EngineError(TOO_LONG, "audio is larger than 250 MB")
    done = 0

    def sink(piece):
        nonlocal done
        if done + len(piece) > MAX_BYTES:
            raise EngineError(TOO_LONG, "audio is larger than 250 MB")
        write(piece)
        done += len(piece)
        if total > 0:
            progress(min(1.0, done / total))

    # The sink enforces the 250 MB limit (as too_long); the read cap is only a backstop.
    resp.read_capped(2 * MAX_BYTES, cancel, sink=sink)
    return Streamed(done)


def fetch_ranges(total: int, get, write, cancel: threading.Event, progress) -> int:
    """Ranged download loop. ``get(start, end)`` returns (HTTP status, body);
    ``total`` 0 = unknown size. A :class:`Streamed` body was written by ``get``
    itself (whole-file answer) and only counts."""
    if total > MAX_BYTES:
        raise EngineError(TOO_LONG, "audio is larger than 250 MB")
    done = 0
    while True:
        if cancel.is_set():
            raise EngineError(CANCELLED, "cancelled")
        start = done
        end = (min(start + CHUNK, total) - 1) if total > 0 else start + CHUNK - 1
        status, body = get(start, end)
        if status == 206:
            whole = False
        elif status == 200 and done == 0:
            whole = True
        elif status == 200:
            raise EngineError(NETWORK, "the server ignored the byte range mid-download")
        elif status == 416 and done > 0 and total == 0:
            break
        elif status == 403:
            if done > 0:
                msg = f"YouTube stopped the download after {done} of {total} bytes"
            else:
                msg = "YouTube refused the audio stream (HTTP 403)"
            raise EngineError(YOUTUBE_UNAVAILABLE, msg)
        else:
            raise EngineError(NETWORK, f"download failed: HTTP {status}")
        if done + len(body) > MAX_BYTES:
            raise EngineError(TOO_LONG, "audio is larger than 250 MB")
        if not isinstance(body, Streamed):
            write(body)
        done += len(body)
        if total > 0:
            progress(min(1.0, done / total))
        if whole or not body or (total > 0 and done >= total) or len(body) < end - start + 1:
            break
    if done == 0:
        raise EngineError(NETWORK, "the download was empty")
    if total > 0 and done < total:
        raise EngineError(NETWORK, f"download incomplete ({done} of {total} bytes)")
    return done

