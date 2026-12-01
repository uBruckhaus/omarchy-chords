import io
import json
import unittest

from engine.protocol import (EOF, MAX_LINE, TOO_LONG_LINE, BadLine, EngineError, Out, encode, error_reply, event,
                             ok_reply, parse_request, read_bounded_line, round3)


def bad(line):
    try:
        parse_request(line)
    except BadLine as b:
        return b.reply
    raise AssertionError("expected a bad line")


class ProtocolTest(unittest.TestCase):
    def test_parses_request_with_params(self):
        r = parse_request('{"id":7,"cmd":"seek","position":12.5}')
        self.assertEqual(r.id, 7)
        self.assertEqual(r.cmd, "seek")
        self.assertEqual(r.f64_param("position"), 12.5)
        self.assertIsNone(r.f64_param("missing"))

    def test_bad_json_gives_bad_request_with_null_id(self):
        e = bad("{nope")
        self.assertIsNone(e["id"])
        self.assertFalse(e["ok"])
        self.assertEqual(e["error"]["code"], "bad_request")
        self.assertEqual(bad('{"id":1,"cmd":"seek","position":NaN}')["error"]["code"], "bad_request")
        self.assertEqual(bad("[1,2]")["error"]["code"], "bad_request")

    def test_missing_cmd_keeps_id(self):
        e = bad('{"id":3}')
        self.assertEqual(e["id"], 3)
        self.assertEqual(e["error"]["code"], "bad_request")
        self.assertEqual(bad('{"id":"x","cmd":5}')["id"], "x")

    def test_missing_or_wrong_id_is_rejected(self):
        for line in ('{"cmd":"hello"}', '{"id":true,"cmd":"hello"}', '{"id":null,"cmd":"hello"}',
                     '{"id":[1],"cmd":"hello"}'):
            e = bad(line)
            self.assertEqual(e["error"]["code"], "bad_request", line)
            self.assertIsNone(e["id"])
        self.assertEqual(parse_request('{"id":"abc","cmd":"hello"}').id, "abc")
        self.assertEqual(parse_request('{"id":2.5,"cmd":"hello"}').id, 2.5)

    def test_wrong_param_type_is_bad_request(self):
        r = parse_request('{"id":1,"cmd":"seek","position":"x"}')
        with self.assertRaises(EngineError) as c:
            r.f64_param("position")
        self.assertEqual(c.exception.code, "bad_request")
        r = parse_request('{"id":1,"cmd":"seek","position":true}')
        with self.assertRaises(EngineError):
            r.f64_param("position")
        r = parse_request('{"id":1,"cmd":"load","path":5}')
        with self.assertRaises(EngineError) as c:
            r.str_param("path")
        self.assertEqual(c.exception.code, "bad_request")
        self.assertIsNone(parse_request('{"id":1,"cmd":"load","path":null}').str_param("path"))

    def test_reply_shapes(self):
        self.assertEqual(ok_reply(1, {"duration": 2.0}), {"id": 1, "ok": True, "duration": 2.0})
        self.assertEqual(ok_reply(1, {"id": 9, "ok": False, "x": 1}), {"id": 1, "ok": True, "x": 1})
        self.assertEqual(error_reply(2, EngineError("too_long", "x")),
                         {"id": 2, "ok": False, "error": {"code": "too_long", "message": "x"}})
        self.assertEqual(event("position", {"t": 1.5, "playing": True}),
                         {"event": "position", "t": 1.5, "playing": True})
        # Sorted keys like serde_json's map; one line.
        self.assertEqual(encode(ok_reply(1, {"b": 1, "a": 2})), '{"a":2,"b":1,"id":1,"ok":true}')

    def test_non_finite_reply_becomes_internal(self):
        got = []
        out = Out(got.append)
        out.reply_ok(4, {"x": float("nan")})
        self.assertEqual(json.loads(got[0])["error"]["code"], "internal")
        self.assertEqual(json.loads(got[0])["id"], 4)

    def test_round3_rounds_half_away_from_zero(self):
        self.assertEqual(round3(0.0005), 0.001)
        self.assertEqual(round3(-0.0005), -0.001)
        self.assertEqual(round3(2.0), 2.0)
        self.assertEqual(round3(1.23449), 1.234)

    def test_bounded_reader_skips_long_lines(self):
        long = "x" * 100
        r = io.BufferedReader(io.BytesIO(f"short\n{long}\nafter\r\nlast".encode()), buffer_size=16)
        self.assertEqual(read_bounded_line(r, 50), "short")
        self.assertIs(read_bounded_line(r, 50), TOO_LONG_LINE)
        self.assertEqual(read_bounded_line(r, 50), "after")
        self.assertEqual(read_bounded_line(r, 50), "last")
        self.assertIs(read_bounded_line(r, 50), EOF)

    def test_bounded_reader_long_line_at_eof(self):
        r = io.BufferedReader(io.BytesIO(b"y" * 80), buffer_size=8)
        self.assertIs(read_bounded_line(r, 50), TOO_LONG_LINE)
        self.assertIs(read_bounded_line(r, 50), EOF)

    def test_crlf_line_of_exactly_max_bytes_is_accepted(self):
        body = "a" * 50
        r = io.BufferedReader(io.BytesIO(f"{body}\r\n{body}a\r\n{body}a\n".encode()), buffer_size=8)
        self.assertEqual(read_bounded_line(r, 50), body)
        self.assertIs(read_bounded_line(r, 50), TOO_LONG_LINE)
        self.assertIs(read_bounded_line(r, 50), TOO_LONG_LINE)
        self.assertIs(read_bounded_line(r, 50), EOF)

    def test_invalid_utf8_is_replaced(self):
        r = io.BufferedReader(io.BytesIO(b'{"id":1,"cmd":"\xff"}\n'))
        self.assertIn("�", read_bounded_line(r, 50))


    def test_lone_surrogate_in_a_reply_is_still_sent(self):
        # CR L3: an unpaired surrogate must not kill the reply.
        import json as _json
        import os as _os
        from engine.protocol import Out
        r, w = _os.pipe()
        try:
            out = Out.stdout(w)
            out.send({"id": 1, "ok": True, "title": "a\udc80b \U0001f3b8"})
            line = _os.read(r, 4096).decode("utf-8")
        finally:
            _os.close(r)
            _os.close(w)
        v = _json.loads(line)
        self.assertEqual(v["title"], "a\ufffdb \U0001f3b8")
        self.assertEqual(v["id"], 1)


    def test_max_line_accepts_large_songs_up_to_2mib(self):
        self.assertEqual(MAX_LINE, 2 * 1024 * 1024)
        # 256 KiB line (larger than old 64 KiB cap) succeeds with default MAX_LINE.
        big = '{"id":1,"cmd":"x","pad":"' + ("a" * (256 * 1024)) + '"}'
        r = io.BufferedReader(io.BytesIO((big + "\n").encode("utf-8")))
        self.assertEqual(read_bounded_line(r), big)
        self.assertIs(read_bounded_line(r), EOF)
        # Just over 2 MiB is still rejected.
        over = b"z" * (MAX_LINE + 1) + b"\nok\n"
        r2 = io.BufferedReader(io.BytesIO(over))
        self.assertIs(read_bounded_line(r2), TOO_LONG_LINE)
        self.assertEqual(read_bounded_line(r2), "ok")


if __name__ == "__main__":
    unittest.main()
