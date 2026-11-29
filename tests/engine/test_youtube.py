import json
import os
import threading
import unittest

from engine import fsutil, youtube
from engine.protocol import EngineError
from engine.youtube import CHUNK, MAX_BYTES

from .helpers import rmtree, temp_dir

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return json.load(f)


def code_of(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except EngineError as e:
        return e.code
    return None


def fmt(itag, mime, bitrate, size):
    return {"itag": itag, "url": f"https://x.googlevideo.com/{itag}", "mimeType": mime,
            "bitrate": bitrate, "contentLength": str(size)}


def run_ranges(total, answers):
    answers = list(answers)
    asked, got = [], bytearray()

    def get(s, e):
        asked.append((s, e))
        return answers.pop(0) if answers else (500, b"")

    try:
        r = youtube.fetch_ranges(total, get, got.extend, threading.Event(), lambda f: None)
    except EngineError as e:
        r = e
    return r, bytes(got), asked


class YoutubeTest(unittest.TestCase):
    def test_parses_youtube_urls(self):
        for u in (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtube.com/watch?feature=share&v=dQw4w9WgXcQ&t=10",
            "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RD",
            "https://youtu.be/dQw4w9WgXcQ?si=abc",
            "https://www.youtube.com/shorts/dQw4w9WgXcQ",
            "https://www.youtube.com/embed/dQw4w9WgXcQ",
            "https://www.youtube.com/live/dQw4w9WgXcQ",
            "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ",
            "  https://www.youtube.com/watch?v=dQw4w9WgXcQ  ",
        ):
            self.assertEqual(youtube.video_id(u), "dQw4w9WgXcQ", u)

    def test_rejects_non_https_and_foreign_urls(self):
        for u in (
            "http://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://example.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=short",
            "https://www.youtube.com/watch?v=dQw4w9WgXc!",
            "https://www.youtube.com/channel/abc",
            "ftp://youtu.be/dQw4w9WgXcQ",
            "not a url",
            "file:///etc/passwd",
            "https://youtube.com.evil.net/watch?v=dQw4w9WgXcQ",
        ):
            self.assertEqual(code_of(youtube.video_id, u), "bad_request", u)

    def test_only_youtube_hosts_over_https(self):
        for u, ok in (
            ("https://rr3---sn-abc.googlevideo.com/videoplayback?x=1", True),
            ("https://www.youtube.com/youtubei/v1/player", True),
            ("https://music.youtube.com/", True),
            ("https://youtube.com/", True),
            ("http://rr3---sn-abc.googlevideo.com/videoplayback", False),
            ("https://googlevideo.com.evil.net/x", False),
            ("https://evil.net/?h=youtube.com", False),
            ("https://evilyoutube.com/", False),
        ):
            self.assertEqual(youtube.allowed_url(u), ok, u)

    def test_player_response_and_stream_choice(self):
        p = youtube.parse_player(fixture("player_ok.json"))
        self.assertEqual(p.title, "Song")
        self.assertEqual(p.length, 200.0)
        self.assertFalse(p.live)
        # 142 (not the default track) and 143 (DRM) and 141 (no URL) are never picked.
        self.assertEqual(youtube.select_stream(p.formats).itag, 140)
        bad = {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in"}}
        with self.assertRaises(EngineError) as c:
            youtube.parse_player(bad)
        self.assertEqual(c.exception.code, "youtube_unavailable")
        self.assertIn("Sign in", c.exception.message)
        self.assertEqual(code_of(youtube.parse_player, {}), "youtube_unavailable")
        live = youtube.parse_player({"playabilityStatus": {"status": "OK"}, "videoDetails": {"isLive": True}})
        self.assertTrue(live.live)

    def test_oversized_streams_are_too_long_not_unavailable(self):
        v = {"playabilityStatus": {"status": "OK"}, "videoDetails": {"lengthSeconds": "800"},
             "streamingData": {"adaptiveFormats": [fmt(140, 'audio/mp4; codecs="mp4a.40.2"', 130000, MAX_BYTES + 1)]}}
        p = youtube.parse_player(v)
        self.assertEqual(code_of(youtube.select_stream, p.formats), "too_long")
        none = youtube.parse_player({"playabilityStatus": {"status": "OK"}})
        self.assertEqual(code_of(youtube.select_stream, none.formats), "youtube_unavailable")

    def test_dolby_mp4_streams_are_not_chosen(self):
        v = {"playabilityStatus": {"status": "OK"}, "videoDetails": {"lengthSeconds": "200"},
             "streamingData": {"adaptiveFormats": [
                 fmt(328, 'audio/mp4; codecs="ec-3"', 384000, 9_000_000),
                 fmt(140, 'audio/mp4; codecs="mp4a.40.2"', 130000, 3_000_000)]}}
        self.assertEqual(youtube.select_stream(youtube.parse_player(v).formats).itag, 140)

    def test_visitor_data_from_html(self):
        html = '<script>ytcfg.set({"visitorData":"CgtabcDEF_-%3D%3D","x":1})</script>'
        self.assertEqual(youtube.find_visitor_data(html), "CgtabcDEF_-%3D%3D")
        self.assertIsNone(youtube.find_visitor_data('"visitorData":"bad<script>"'))
        self.assertIsNone(youtube.find_visitor_data("nothing here"))

    def test_ranged_download_in_pieces(self):
        total = CHUNK * 2 + 10
        r, got, asked = run_ranges(total, [(206, b"\1" * CHUNK), (206, b"\2" * CHUNK), (206, b"\3" * 10)])
        self.assertEqual(r, total)
        self.assertEqual(len(got), total)
        self.assertEqual(asked, [(0, CHUNK - 1), (CHUNK, 2 * CHUNK - 1), (2 * CHUNK, total - 1)])

    def test_download_edge_cases(self):
        # 403 after the first piece: the "first minute only" wall.
        r, _, _ = run_ranges(CHUNK * 3, [(206, bytes(CHUNK)), (403, b"")])
        self.assertEqual(r.code, "youtube_unavailable")
        # 200 (whole file) in the middle would corrupt the file.
        r, _, _ = run_ranges(CHUNK * 3, [(206, bytes(CHUNK)), (200, bytes(100))])
        self.assertEqual(r.code, "network")
        # An empty answer never becomes an empty audio file.
        r, _, _ = run_ranges(0, [(206, b"")])
        self.assertEqual(r.code, "network")
        r, _, _ = run_ranges(MAX_BYTES + 1, [])
        self.assertEqual(r.code, "too_long")
        # Whole file at once (no range support) is fine.
        r, got, _ = run_ranges(500, [(200, b"\x09" * 500)])
        self.assertEqual((r, len(got)), (500, 500))
        # Short read before the declared size.
        r, _, _ = run_ranges(CHUNK * 2, [(206, bytes(100))])
        self.assertEqual(r.code, "network")
        # Unknown size ends with 416 after data.
        r, got, _ = run_ranges(0, [(206, bytes(CHUNK)), (416, b"")])
        self.assertEqual(r, CHUNK)
        r, _, _ = run_ranges(100, [(500, b"")])
        self.assertEqual(r.code, "network")

    def test_cancel_between_ranges(self):
        ev = threading.Event()

        def get(s, e):
            ev.set()
            return 206, bytes(e - s + 1)

        with self.assertRaises(EngineError) as c:
            youtube.fetch_ranges(CHUNK * 3, get, lambda b: None, ev, lambda f: None)
        self.assertEqual(c.exception.code, "cancelled")

    def test_existing_audio_is_reused_offline_but_symlinks_are_not(self):
        d = temp_dir("yt-reuse")
        try:
            with open(os.path.join(d, youtube.AUDIO_FILE), "wb") as f:
                f.write(b"x")
            seen = []
            r = youtube.download("https://youtu.be/dQw4w9WgXcQ", d, threading.Event(), seen.append)
            self.assertTrue(r.reused)
            self.assertEqual(r.path, os.path.join(d, youtube.AUDIO_FILE))
            self.assertEqual(seen, [1.0])
            # A symlink named audio.m4a is never reused (cancelled before any network).
            os.remove(os.path.join(d, youtube.AUDIO_FILE))
            with open(os.path.join(d, "outside.wav"), "wb") as f:
                f.write(b"x")
            os.symlink(os.path.join(d, "outside.wav"), os.path.join(d, youtube.AUDIO_FILE))
            ev = threading.Event()
            ev.set()
            self.assertEqual(code_of(youtube.download, "https://youtu.be/dQw4w9WgXcQ", d, ev, lambda f: None),
                             "cancelled")
            # A symlinked dest_dir is refused.
            link = os.path.join(d, "lib-link")
            os.symlink(d, link)
            self.assertEqual(code_of(youtube.download, "https://youtu.be/dQw4w9WgXcQ", link, threading.Event(),
                                     lambda f: None), "io")
            # A missing dest_dir is created privately.
            new = os.path.join(d, "song")
            self.assertEqual(code_of(youtube.download, "https://youtu.be/dQw4w9WgXcQ", new, ev, lambda f: None),
                             "cancelled")
            self.assertEqual(os.stat(new).st_mode & 0o777, 0o700)
        finally:
            rmtree(d)

    def test_refused_player_request_falls_through_to_next_client(self):
        for st in (400, 403, 429):
            self.assertEqual(youtube.player_status_error(st).code, "youtube_unavailable", st)
        self.assertEqual(youtube.player_status_error(503).code, "network")

    def test_whole_file_answer_may_be_large(self):
        self.assertGreater(youtube.body_cap(200, 0), 6 * 1024 * 1024)
        self.assertEqual(youtube.body_cap(206, 0), CHUNK * 2)
        self.assertEqual(youtube.body_cap(200, CHUNK), CHUNK * 2)

    def test_whole_file_answer_streams_to_the_file(self):
        # agy M3: an HTTP 200 whole-file answer is written piece by piece
        # (never buffered in RAM) and reports progress on the way.
        pieces = [b"\x01" * 65536] * 5 + [b"\x02" * 100]

        class Raw:
            def getheader(self, name):
                return str(65536 * 5 + 100) if name == "Content-Length" else None

            def read1(self, _n):
                return pieces.pop(0) if pieces else b""

        class Conn:
            def close(self):
                pass

        resp = youtube._Response(200, [], Conn(), Raw())
        written, prog = [], []
        body = youtube.stream_whole(resp, written.append, threading.Event(), prog.append, 0)
        self.assertIsInstance(body, youtube.Streamed)
        self.assertEqual(len(body), 65536 * 5 + 100)
        self.assertEqual(len(written), 6, "one write per network piece")
        self.assertEqual(len(prog), 6)
        self.assertAlmostEqual(prog[-1], 1.0)
        # fetch_ranges only counts a streamed body, it never writes it twice.
        r, got, _ = run_ranges(500, [(200, youtube.Streamed(500))])
        self.assertEqual((r, len(got)), (500, 0))

    def test_whole_file_answer_over_the_cap_is_too_long(self):
        class Raw:
            def getheader(self, _name):
                return None

            def read1(self, _n):
                return b"\0" * 65536

        class Conn:
            def close(self):
                pass

        old = youtube.MAX_BYTES
        youtube.MAX_BYTES = 65536 * 3
        try:
            resp = youtube._Response(200, [], Conn(), Raw())
            self.assertEqual(code_of(youtube.stream_whole, resp, lambda b: None, threading.Event(),
                                     lambda f: None, 0), "too_long")
        finally:
            youtube.MAX_BYTES = old

    def test_refused_redirect_on_the_visitor_page_is_not_read(self):
        # agy M3: Http.request returns a refused 3xx already closed; it must
        # not be read as the page.
        class Resp:
            status = 302
            closed = False

            def close(self):
                Resp.closed = True

            def header_all(self, _n):
                return []

            def read_capped(self, *_a, **_k):
                raise AssertionError("read a closed redirect")

        class FakeHttp:
            cancel = None

            def request(self, *_a, **_k):
                return Resp()

        self.assertEqual(code_of(youtube.visitor_data, FakeHttp()), "youtube_unavailable")
        self.assertTrue(Resp.closed)

    def test_unexpected_error_in_the_download_closes_the_file(self):
        # agy M3: the .part fd is closed on every path, not only on EngineError.
        d = temp_dir("yt-fd")
        saved = (youtube.player_request, youtube.select_stream, youtube.fetch_ranges)
        try:
            youtube.player_request = lambda *_a: youtube.PlayerInfo("t", 100.0, False, [])
            youtube.select_stream = lambda _f: youtube.Fmt(140, "https://x.googlevideo.com/a", "audio/mp4",
                                                           128000, 1000, True, False)

            def boom(*_a):
                raise RuntimeError("boom")

            youtube.fetch_ranges = boom
            client = youtube.CLIENTS[0]
            before = len(os.listdir("/proc/self/fd"))
            temp = []
            with self.assertRaises(RuntimeError):
                youtube.fetch("dQw4w9WgXcQ", os.path.join(d, youtube.AUDIO_FILE), 600.0, threading.Event(),
                              lambda f: None, temp, [client])
            self.assertEqual(len(os.listdir("/proc/self/fd")), before)
            for t in temp:
                fsutil.discard(t)
        finally:
            youtube.player_request, youtube.select_stream, youtube.fetch_ranges = saved
            rmtree(d)

    def test_clients_in_the_same_order(self):
        self.assertEqual([c.name for c in youtube.CLIENTS], ["IOS_PRODUCER", "VISIONOS"])
        self.assertEqual([c.needs_visitor for c in youtube.CLIENTS], [False, True])

    def test_parse_search_extracts_valid_videos_and_filters_shorts_and_long(self):
        payload = fixture("search.json")
        got = youtube.parse_search_results(payload, 6, 1800)
        self.assertEqual([v.id for v in got], ["MMFj8uDubsE", "vmDDOFXSgAs"])
        self.assertEqual(got[0].duration_seconds, 171)
        self.assertEqual(got[0].url, "https://www.youtube.com/watch?v=MMFj8uDubsE")
        self.assertEqual(got[0].channel, "Bob Dylan")
        self.assertEqual(got[1].duration_seconds, 330)
        self.assertEqual(got[1].channel, "Dave Brubeck")
        self.assertEqual(got[0].to_json()["duration_text"], "2:51")
        capped = youtube.parse_search_results(payload, 1, 1800)
        self.assertEqual([v.id for v in capped], ["MMFj8uDubsE"])

    def test_parse_duration_text_handles_edge_cases(self):
        self.assertEqual(youtube.parse_duration_text("0:45"), 45)
        self.assertEqual(youtube.parse_duration_text("2:51"), 171)
        self.assertEqual(youtube.parse_duration_text("1:02:03"), 3723)
        for s in ("5:75", "1:65:00", "1:2:3:4", "LIVE", "", "-1:00"):
            self.assertIsNone(youtube.parse_duration_text(s), s)

    def test_search_rejects_bad_queries_without_network(self):
        self.assertEqual(code_of(youtube.search, "   ", 6, 1800), "bad_request")
        self.assertEqual(code_of(youtube.search, "x" * 201, 6, 1800), "bad_request")

    def test_http_refuses_foreign_hosts(self):
        h = youtube.Http("ua")
        self.assertEqual(code_of(h.request, "GET", "https://example.com/"), "network")
        self.assertEqual(code_of(h.request, "GET", "http://www.youtube.com/"), "network")


@unittest.skipUnless(os.environ.get("CHORDS_TEST_NETWORK"), "real YouTube download: set CHORDS_TEST_NETWORK=1")
class YoutubeNetworkTest(unittest.TestCase):
    def test_youtube_real_download_full_song(self):
        from engine import decode
        d = temp_dir("yt-real")
        try:
            r = youtube.download("https://www.youtube.com/watch?v=rm9coqlk8fY", d, threading.Event(), lambda f: None)
            self.assertFalse(r.reused)
            self.assertIn("Heaven", r.title or "")
            dec = decode.decode_file(r.path)
            self.assertLess(abs(dec.duration - 151.0), 3.0)
            self.assertEqual(os.stat(r.path).st_mode & 0o777, 0o600)
        finally:
            rmtree(d)

    def test_real_search(self):
        got = youtube.search("knockin on heavens door bob dylan", 3, 1800)
        self.assertTrue(got)
        self.assertTrue(all(len(v.id) == 11 for v in got))


if __name__ == "__main__":
    unittest.main()
