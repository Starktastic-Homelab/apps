"""Tests for relay.py: python3 -m unittest discover -s services/health/meal-relay/manifests -v"""

import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

import relay

MCP_TOKEN = "m" * 40
PHOTO_TOKEN = "p" * 40
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
JPEG = b"\xff\xd8\xff\xe0" + b"x" * 100
ENV = {
    "MCP_TOKEN": MCP_TOKEN,
    "PHOTO_TOKEN": PHOTO_TOKEN,
    "NOCTURNE_URL": "http://nocturne.health:8080",
    "NOCTURNE_TOKEN": "noc_secret",
    "IMMICH_URL": "http://immich-main.media:2283/api",
    "IMMICH_API_KEY": "immich_secret",
    "IMMICH_ALBUM_ID": "73850e50-28d4-47b6-850c-cd2cdb0d70a8",
}
MEAL = {"entry_id": "meal-20261220-1200", "description": "Shakshuka with two pita", "carbs_low": 60, "carbs_high": 80}
ACCESS_HEADER = '{"cf-access-client-id": "a", "cf-access-client-secret": "b"}'


def random_jpeg(size=2 * 1024 * 1024):
    """JPEG magic, every byte value, CR/LF runs and a fake boundary line, then random bytes."""
    head = b"\xff\xd8\xff" + bytes(range(256)) + b"\r\n\r\n--meal-relay-x\r\n" + b"\r" * 50 + b"\n" * 50
    return head + os.urandom(size - len(head))


def photo_form(photo, fields=None):
    return relay.multipart_body(fields or {}, "photo", "p.jpg", "image/jpeg", photo)


def rpc(method, params=None, rid=1):
    msg = {"jsonrpc": "2.0", "method": method}
    if rid is not None:
        msg["id"] = rid
    if params is not None:
        msg["params"] = params
    return json.dumps(msg).encode()


def call_tool(args, rid=7):
    return rpc("tools/call", {"name": "log_meal", "arguments": args}, rid)


class FakeUpstreams:
    def __init__(self, entry_error=None, photo_error=None, photo_result="uploaded"):
        self.entries, self.photos = [], []
        self.entry_error, self.photo_error, self.photo_result = entry_error, photo_error, photo_result

    def write_entry(self, meal, now):
        if self.entry_error:
            raise relay.UpstreamError(self.entry_error)
        self.entries.append(meal)

    def upload_photo(self, photo):
        if self.photo_error:
            raise relay.UpstreamError(self.photo_error)
        self.photos.append(photo)
        return self.photo_result


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def send(r, path, body, token=None, ctype="application/json", method="POST", extra=None, length=None):
    """Call Relay.handle as the HTTP handler would; returns (status, body, the lengths read)."""
    headers = {"x-api-key": token if token is not None else (MCP_TOKEN if path == "/mcp" else PHOTO_TOKEN)}
    headers["content-type"] = ctype
    headers["content-length"] = str(len(body) if length is None else length)
    headers.update(extra or {})
    reads = []

    def read(n, limit):
        reads.append(n)
        return body[:n]

    status, out = r.handle(method, path, headers, read)
    return status, out, reads


def send_photo(r, photo, fields=None, **kw):
    body, ctype = photo_form(photo, fields)
    return send(r, "/v1/photos", body, ctype=ctype, **kw)[:2]


def tool_text(out):
    return out["result"]["content"][0]["text"]


class Base(unittest.TestCase):
    def make(self, **kw):
        self.up = FakeUpstreams(**kw)
        self.clock = Clock()
        env = dict(ENV, RATE_PER_MINUTE="3", RATE_PER_HOUR="5", BAD_AUTH_PER_HOUR="2", MCP_REQUESTS_PER_HOUR="50")
        return relay.Relay(env, self.up, self.clock, lambda: NOW)


class McpTests(Base):
    def test_initialize_and_notification(self):
        r = self.make()
        status, out, _ = send(r, "/mcp", rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}))
        self.assertEqual(status, 200)
        self.assertEqual(out["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(out["result"]["capabilities"], {"tools": {"listChanged": False}})
        out = send(r, "/mcp", rpc("initialize", {"protocolVersion": "2099-01-01"}))[1]
        self.assertIn(out["result"]["protocolVersion"], relay.MCP_VERSIONS)
        self.assertEqual(send(r, "/mcp", rpc("notifications/initialized", rid=None))[:2], (202, None))
        self.assertEqual(send(r, "/mcp", rpc("ping"))[1]["result"], {})

    def test_tools_list_is_one_write_tool(self):
        out = send(self.make(), "/mcp", rpc("tools/list"))[1]
        [tool] = out["result"]["tools"]
        self.assertEqual(tool["name"], "log_meal")
        self.assertNotIn("photo", tool["inputSchema"]["properties"])
        self.assertFalse(tool["annotations"]["readOnlyHint"])
        self.assertTrue(tool["annotations"]["idempotentHint"])

    def test_log_meal(self):
        r = self.make()
        status, out, _ = send(r, "/mcp", call_tool(dict(MEAL, meal_name="Lunch")))
        self.assertEqual((status, out["id"], out["result"]["isError"]), (200, 7, False))
        self.assertEqual(out["result"]["structuredContent"], {"ok": True, "entry_id": MEAL["entry_id"]})
        self.assertIn("60-80 g", tool_text(out))
        meal = self.up.entries[0]
        self.assertEqual((meal["low"], meal["high"], meal["consumed_at"], meal["meal_name"]), (60, 80, NOW, "Lunch"))

    def test_invalid_arguments_are_tool_errors(self):
        r = self.make()
        cases = {
            "entry_id": "short",
            "description": "",
            "carbs_low": 90,
            "carbs_high": "80",
            "consumed_at": "2026-12-17T12:00:00Z",
            "meal_name": "x" * 51,
        }
        for field, value in cases.items():
            with self.subTest(field=field):
                status, out, _ = send(r, "/mcp", call_tool(dict(MEAL, **{field: value})))
                self.assertEqual((status, out["result"]["isError"]), (200, True))
                self.assertTrue(tool_text(out).startswith("Not logged:"))
                self.clock.t += 3601
        self.assertTrue(send(r, "/mcp", call_tool(dict(MEAL, carbs_low=True)))[1]["result"]["isError"])
        self.assertTrue(send(r, "/mcp", call_tool(dict(MEAL, photo="x")))[1]["result"]["isError"])
        self.assertTrue(send(r, "/mcp", call_tool("nope"))[1]["result"]["isError"])
        self.assertEqual(self.up.entries, [])

    def test_consumed_at(self):
        r = self.make()
        send(r, "/mcp", call_tool(dict(MEAL, consumed_at="2026-12-20T13:30:00+02:00")))
        self.assertEqual(self.up.entries[0]["consumed_at"], datetime(2026, 12, 20, 11, 30, tzinfo=timezone.utc))
        out = send(r, "/mcp", call_tool(dict(MEAL, consumed_at="2026-12-20T12:00:00")))[1]
        self.assertIn("UTC offset", tool_text(out))

    def test_upstream_error_text_has_no_body(self):
        out = send(self.make(entry_error="nocturne returned 500"), "/mcp", call_tool(MEAL))[1]
        self.assertTrue(out["result"]["isError"])
        self.assertEqual(tool_text(out), "Not logged: nocturne returned 500. Retrying with the same entry_id is safe.")

    def test_protocol_errors(self):
        r = self.make()
        self.assertEqual(send(r, "/mcp", b"{nope")[1]["error"]["code"], -32700)
        self.assertEqual(send(r, "/mcp", json.dumps([json.loads(rpc("ping"))]).encode())[1]["error"]["code"], -32600)
        self.assertEqual(send(r, "/mcp", rpc("resources/list"))[1]["error"]["code"], -32601)
        bad_tool = rpc("tools/call", {"name": "read_meals", "arguments": {}})
        self.assertEqual(send(r, "/mcp", bad_tool)[1]["error"]["code"], -32602)

    def test_write_rate_limit(self):
        r = self.make()
        results = [send(r, "/mcp", call_tool(MEAL))[1]["result"]["isError"] for _ in range(4)]
        self.assertEqual(results, [False, False, False, True])
        self.assertEqual(send(r, "/mcp", rpc("tools/list"))[0], 200)  # chatter has its own budget

    def test_request_rate_limit(self):
        r = self.make()
        statuses = [send(r, "/mcp", rpc("ping"))[0] for _ in range(51)]
        self.assertEqual(statuses[-2:], [200, 429])

    def test_origin_is_ignored(self):
        # The MCP Origin check guards local servers against DNS rebinding; here the tokens are the lock.
        self.assertEqual(send(self.make(), "/mcp", rpc("ping"), extra={"origin": "https://claude.ai"})[0], 200)

    def test_body_cap(self):
        self.assertEqual(send(self.make(), "/mcp", rpc("ping"), length=relay.MAX_MCP_BODY + 1)[0], 413)


class AuthTests(Base):
    def test_each_door_takes_only_its_own_token(self):
        r = self.make()
        status, _, reads = send(r, "/mcp", rpc("ping"), token=PHOTO_TOKEN)
        self.assertEqual((status, reads), (401, []))
        self.assertEqual(send_photo(r, JPEG, token=MCP_TOKEN)[0], 401)

    def test_bad_auth_budget_is_separate(self):
        r = self.make()
        self.assertEqual([send(r, "/mcp", rpc("ping"), token="x")[0] for _ in range(3)], [401, 401, 429])
        self.assertEqual(send(r, "/mcp", rpc("ping"))[0], 200)

    def test_routes(self):
        r = self.make()
        self.assertEqual(send(r, "/mcp", b"", method="GET")[0], 405)
        self.assertEqual(send(r, "/mcp", b"", method="DELETE")[0], 405)
        self.assertEqual(send(r, "/v1/meals", b"")[0], 404)
        self.assertEqual(r.handle("GET", "/healthz", {}, None), (200, {"ok": True}))

    def test_tokens_must_differ(self):
        with self.assertRaises(SystemExit):
            relay.Relay(dict(ENV, PHOTO_TOKEN=MCP_TOKEN), FakeUpstreams())
        with self.assertRaises(SystemExit):
            relay.Relay(dict(ENV, MCP_TOKEN="short"), FakeUpstreams())


class PhotoTests(Base):
    def test_photo(self):
        status, out = send_photo(self.make(), JPEG, {"taken_at": "2026-12-19T09:00:00+02:00"})
        self.assertEqual((status, out), (200, {"ok": True, "photo": "uploaded"}))
        self.assertEqual(self.up.photos[0]["taken_at"], datetime(2026, 12, 19, 7, 0, tzinfo=timezone.utc))

    def test_photo_rules(self):
        r = self.make()
        self.assertEqual(send_photo(r, b"GIF89a....")[0], 415)
        self.assertEqual(send_photo(r, JPEG, {"taken_at": "2026-12-01T00:00:00Z"})[0], 400)
        self.assertEqual(send_photo(r, JPEG, {"entry_id": "x"})[0], 400)
        self.clock.t += 3601
        self.assertEqual(send(r, "/v1/photos", b"{}")[0], 415)
        self.assertEqual(send(r, "/v1/photos", b"", length=relay.MAX_BODY + 1)[0], 413)
        self.assertEqual(send_photo(r, b"\xff\xd8\xff" + b"x" * relay.MAX_PHOTO)[0], 413)
        self.assertEqual(self.up.photos, [])

    def test_photo_upstream_error(self):
        status, out = send_photo(self.make(photo_error="immich returned 500"), JPEG)
        self.assertEqual((status, out), (502, {"ok": False, "error": "immich returned 500"}))

    def test_photo_rate_limit_is_separate_from_meals(self):
        r = self.make()
        self.assertEqual([send_photo(r, JPEG)[0] for _ in range(4)], [200, 200, 200, 429])
        self.assertFalse(send(r, "/mcp", call_tool(MEAL))[1]["result"]["isError"])


class PayloadTests(unittest.TestCase):
    def test_nocturne_import_carries_the_midpoint(self):
        meal = relay.parse_meal(dict(MEAL, meal_name="Lunch"), NOW)
        [entry] = relay.nocturne_import(meal, "claude-meals", NOW)
        self.assertEqual((entry["carbs"], entry["food"]["carbs"]), (70, 70))
        self.assertEqual(entry["servingDescription"], "Claude estimate 60-80 g carbs")
        self.assertEqual(entry["externalEntryId"], MEAL["entry_id"])
        self.assertEqual(entry["food"]["name"], MEAL["description"])
        self.assertIn("60-80 g", entry["servingDescription"])
        self.assertLessEqual(len(entry["servingDescription"]), 100)
        self.assertEqual(entry["consumedAt"], "2026-12-20T12:00:00Z")

    def test_midpoint(self):
        for low, high, mid in ((24, 34, 29), (45, 60, 52.5), (0, 0, 0), (10, 10, 10)):
            with self.subTest(low=low, high=high):
                self.assertEqual(relay.midpoint({"low": low, "high": high}), mid)
        self.assertIsInstance(relay.midpoint({"low": 24, "high": 34}), int)

    def test_note(self):
        meal = relay.parse_meal(dict(MEAL, meal_name="Lunch", consumed_at="2026-12-20T13:30:00+02:00"), NOW)
        note = relay.nocturne_note(meal, "claude-meals")
        self.assertEqual(note["timestamp"], "2026-12-20T11:30:00Z")
        self.assertEqual((note["dataSource"], note["syncIdentifier"]), ("claude-meals", MEAL["entry_id"]))
        self.assertEqual(note["text"], "Lunch: Shakshuka with two pita (Claude estimate 60-80 g carbs)")
        self.assertFalse(note["isAnnouncement"])

    def test_photo_types(self):
        self.assertEqual(relay.photo_type(b"\x89PNG\r\n\x1a\nxx"), ("image/png", "png"))
        self.assertEqual(relay.photo_type(b"RIFF\0\0\0\0WEBPxx"), ("image/webp", "webp"))
        self.assertEqual(relay.photo_type(b"\0\0\0\x18ftypheicxx"), ("image/heic", "heic"))
        self.assertIsNone(relay.photo_type(b"<svg"))

    def test_multipart_binary_round_trip(self):
        data = random_jpeg()
        body, ctype = photo_form(data, {"taken_at": "2026-12-20T12:00:00Z"})
        fields, files = relay.parse_multipart(ctype, body)
        self.assertEqual(fields, {"taken_at": "2026-12-20T12:00:00Z"})
        self.assertEqual(hashlib.sha256(files["photo"][1]).digest(), hashlib.sha256(data).digest())

    def test_multipart_edges(self):
        quoted = b'--b1\r\nContent-Disposition: form-data; name="taken_at"\r\n\r\nnow\r\n--b1--\r\n'
        self.assertEqual(relay.parse_multipart('multipart/form-data; boundary="b1"', quoted), ({"taken_at": "now"}, {}))
        bad = {
            "no closing delimiter": b'--b1\r\nContent-Disposition: form-data; name="a"\r\n\r\nx',
            "no boundary in body": b"hello",
            "junk after delimiter": b"--b1junk",
            "repeated field": quoted.replace(b"--b1--", b'--b1\r\nContent-Disposition: form-data; name="taken_at"\r\n\r\nx\r\n--b1--'),
            "unnamed part": b"--b1\r\nContent-Type: text/plain\r\n\r\nx\r\n--b1--\r\n",
        }
        for case, body in bad.items():
            with self.subTest(case=case), self.assertRaises(relay.Rejected) as ctx:
                relay.parse_multipart("multipart/form-data; boundary=b1", body)
            self.assertEqual(ctx.exception.status, 400)
        for ctype in ("multipart/form-data", "multipart/mixed; boundary=b1", "application/json"):
            with self.subTest(ctype=ctype), self.assertRaises(relay.Rejected) as ctx:
                relay.parse_multipart(ctype, quoted)
            self.assertEqual(ctx.exception.status, 415)

    def test_chunked_reader(self):
        ok = io.BytesIO(b"4;ext=1\r\nWiki\r\n5\r\npedia\r\n0\r\nX-Trailer: 1\r\n\r\n")
        self.assertEqual(relay.read_chunked(ok, 100), b"Wikipedia")
        with self.assertRaises(relay.Rejected) as big:
            relay.read_chunked(io.BytesIO(b"10\r\n" + b"x" * 16 + b"\r\n0\r\n\r\n"), 15)
        self.assertEqual(big.exception.status, 413)
        for bad in (b"zz\r\n", b"4\r\nWik", b"4\r\nWikiXX0\r\n\r\n", b""):
            with self.subTest(bad=bad), self.assertRaises(relay.Rejected) as ctx:
                relay.read_chunked(io.BytesIO(bad), 100)
            self.assertEqual(ctx.exception.status, 400)

    def test_log_line_carries_no_secrets(self):
        out = relay.tool_result("Logged x", True, "meal-20261220-1200")
        line = relay.log_line("POST", "/mcp", 200, 5, relay.rpc_result(1, out))
        self.assertEqual(line, "POST /mcp 200 5ms ok=True entry=meal-20261220-1200 photo=- error=-")
        line = relay.log_line("POST", "/mcp", 400, 1, relay.rpc_error(None, -32700, "parse error"))
        self.assertIn("error=parse error", line)


class FakeResponse(io.BytesIO):
    def __init__(self, status, payload):
        super().__init__(json.dumps(payload).encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class UpstreamsTests(unittest.TestCase):
    def setUp(self):
        self.requests = []

    def opener(self, answers):
        def open_(req, timeout):
            self.requests.append(req)
            status, payload = answers.pop(0)
            if status >= 400:
                raise urllib.error.HTTPError(req.full_url, status, "err", {}, io.BytesIO(b'{"secret":"leak"}'))
            return FakeResponse(status, payload)

        return open_

    def test_write_entry_requests(self):
        up = relay.Upstreams(ENV, self.opener([(200, [{"id": "x"}]), (201, {"id": "n1"})]))
        up.write_entry(relay.parse_meal(MEAL, NOW), NOW)
        entry, note = self.requests
        self.assertEqual(entry.full_url, "http://nocturne.health:8080/api/v4/connector-food-entries/import")
        self.assertEqual(entry.get_header("Authorization"), "Bearer noc_secret")
        self.assertEqual(json.loads(entry.data)[0]["connectorSource"], "claude-meals")
        self.assertEqual(note.full_url, "http://nocturne.health:8080/api/v4/observations/notes")
        self.assertEqual(note.get_header("Authorization"), "Bearer noc_secret")
        self.assertEqual(json.loads(note.data)["syncIdentifier"], MEAL["entry_id"])

    def test_note_failure_fails_the_call(self):
        up = relay.Upstreams(ENV, self.opener([(200, [{"id": "x"}]), (403, None)]))
        with self.assertRaises(relay.UpstreamError) as ctx:
            up.write_entry(relay.parse_meal(MEAL, NOW), NOW)
        self.assertEqual(str(ctx.exception), "nocturne notes returned 403")
        up = relay.Upstreams(ENV, self.opener([(200, [{"id": "x"}]), (200, None)]))
        with self.assertRaises(relay.UpstreamError):
            up.write_entry(relay.parse_meal(MEAL, NOW), NOW)

    def test_write_entry_empty_answer_fails(self):
        up = relay.Upstreams(ENV, self.opener([(200, [])]))
        with self.assertRaises(relay.UpstreamError):
            up.write_entry(relay.parse_meal(MEAL, NOW), NOW)

    def test_error_body_is_not_passed_on(self):
        up = relay.Upstreams(ENV, self.opener([(500, None)]))
        with self.assertRaises(relay.UpstreamError) as ctx:
            up.write_entry(relay.parse_meal(MEAL, NOW), NOW)
        self.assertEqual(str(ctx.exception), "nocturne returned 500")

    def photo(self):
        return relay.parse_photo({}, {"photo": ("p.jpg", JPEG)}, NOW)

    def test_upload_photo_round_trip(self):
        up = relay.Upstreams(ENV, self.opener([(201, {"id": "a1"}), (200, [{"id": "a1", "success": True}])]))
        self.assertEqual(up.upload_photo(self.photo()), "uploaded")
        upload, add = self.requests
        self.assertEqual(upload.full_url, "http://immich-main.media:2283/api/assets")
        self.assertEqual(upload.get_header("X-api-key"), "immich_secret")
        fields, files = relay.parse_multipart(upload.get_header("Content-type"), upload.data)
        self.assertEqual(fields["fileCreatedAt"], "2026-12-20T12:00:00Z")
        self.assertEqual(files["assetData"], ("meal-20261220T120000Z.jpg", JPEG))
        self.assertEqual(add.full_url, f"http://immich-main.media:2283/api/albums/{ENV['IMMICH_ALBUM_ID']}/assets")
        self.assertEqual((add.get_method(), json.loads(add.data)), ("PUT", {"ids": ["a1"]}))

    def test_duplicate_photo_retry(self):
        answers = [(200, {"id": "a1", "status": "duplicate"}), (200, [{"id": "a1", "success": False, "error": "duplicate"}])]
        self.assertEqual(relay.Upstreams(ENV, self.opener(answers)).upload_photo(self.photo()), "duplicate")

    def test_album_refusal_fails(self):
        answers = [(201, {"id": "a1"}), (200, [{"id": "a1", "success": False, "error": "no_permission"}])]
        with self.assertRaises(relay.UpstreamError):
            relay.Upstreams(ENV, self.opener(answers)).upload_photo(self.photo())


class HttpTests(unittest.TestCase):
    """The real server: headers, chunked bodies, curl, and Authorization never reaching the relay."""

    def setUp(self):
        self.up = FakeUpstreams()
        self.relay = relay.Relay(ENV, self.up, now=lambda: NOW)
        seen = self.seen = []
        handle = self.relay.handle

        def spy(method, path, headers, read_body):
            seen.append(headers)
            return handle(method, path, headers, read_body)

        self.relay.handle = spy
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), relay.make_handler(self.relay))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, path, headers, body):
        req = urllib.request.Request(self.url + path, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                return r.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def mcp_headers(self):
        return {
            "x-api-key": MCP_TOKEN,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": ACCESS_HEADER,
        }

    def test_mcp_session_like_a_client(self):
        h = self.mcp_headers()
        init = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
        status, out = self.post("/mcp", h, rpc("initialize", init))
        self.assertEqual((status, out["result"]["serverInfo"]["name"]), (200, "meal-relay"))
        self.assertEqual(self.post("/mcp", h, rpc("notifications/initialized", rid=None)), (202, None))
        self.assertEqual(self.post("/mcp", h, rpc("tools/list", rid=2))[1]["result"]["tools"][0]["name"], "log_meal")
        status, out = self.post("/mcp", h, call_tool(MEAL, rid=3))
        self.assertEqual((status, out["result"]["isError"]), (200, False))
        self.assertEqual(len(self.up.entries), 1)
        self.assertTrue(self.seen and all("authorization" not in s for s in self.seen))

    def test_chunked_mcp_like_cloudflared(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        body = call_tool(MEAL)
        conn.request("POST", "/mcp", body=iter([body[:10], body[10:]]), headers=self.mcp_headers(), encode_chunked=True)
        resp = conn.getresponse()
        out = json.loads(resp.read())
        conn.close()
        self.assertEqual((resp.status, out["result"]["isError"]), (200, False))

    def test_chunked_photo_like_cloudflared(self):
        data = random_jpeg()
        body, ctype = photo_form(data)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        chunks = (body[i : i + 65536] for i in range(0, len(body), 65536))
        headers = {"x-api-key": PHOTO_TOKEN, "Content-Type": ctype}
        conn.request("POST", "/v1/photos", body=chunks, headers=headers, encode_chunked=True)
        resp = conn.getresponse()
        out = json.loads(resp.read())
        conn.close()
        self.assertEqual((resp.status, out), (200, {"ok": True, "photo": "uploaded"}))
        self.assertEqual(self.up.photos[0]["data"], data)

    @unittest.skipUnless(shutil.which("curl"), "curl not installed")
    def test_real_curl_photo(self):
        """What the Shortcut sends: one file part plus taken_at; curl adds Expect: 100-continue above 1 MiB."""
        data = random_jpeg()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "meal.jpg")
            with open(path, "wb") as f:
                f.write(data)
            cmd = [
                "curl", "-sS", "--fail-with-body", self.url + "/v1/photos",
                "-H", f"Authorization: {ACCESS_HEADER}",
                "-H", f"x-api-key: {PHOTO_TOKEN}",
                "--form-string", "taken_at=2026-12-20T13:03:00+02:00",
                "-F", f"photo=@{path}",
            ]  # fmt: skip
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(json.loads(out.stdout), {"ok": True, "photo": "uploaded"})
        self.assertEqual(self.up.photos[0]["data"], data)
        self.assertEqual(self.up.photos[0]["taken_at"], datetime(2026, 12, 20, 11, 3, tzinfo=timezone.utc))

    def test_unauthorized(self):
        h = dict(self.mcp_headers(), **{"x-api-key": "nope"})
        self.assertEqual(self.post("/mcp", h, rpc("ping"))[0], 401)

    def test_healthz(self):
        with urllib.request.urlopen(self.url + "/healthz", timeout=10) as r:
            self.assertEqual(json.loads(r.read()), {"ok": True})


if __name__ == "__main__":
    unittest.main()
