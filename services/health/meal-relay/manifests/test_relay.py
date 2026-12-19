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
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

import relay

TOKEN = "t" * 40
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
JPEG = b"\xff\xd8\xff\xe0" + b"x" * 100
ENV = {
    "RELAY_TOKEN": TOKEN,
    "NOCTURNE_URL": "http://nocturne.health:8080",
    "NOCTURNE_TOKEN": "noc_secret",
    "IMMICH_URL": "http://immich-main.media:2283/api",
    "IMMICH_API_KEY": "immich_secret",
    "IMMICH_ALBUM_ID": "73850e50-28d4-47b6-850c-cd2cdb0d70a8",
}


def form(fields, photo=None, filename="p.jpg"):
    if photo is not None:
        return relay.multipart_body(fields, "photo", filename, "image/jpeg", photo)
    b = "b0undary"
    out = "".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
    return (out + f"--{b}--\r\n").encode(), f"multipart/form-data; boundary={b}"


GOOD = {"entry_id": "meal-20261220-1200", "description": "Shakshuka with two pita", "carbs_low": "60", "carbs_high": "80"}


class FakeUpstreams:
    def __init__(self, entry_error=None, photo_error=None, photo_result="uploaded"):
        self.entries, self.photos = [], []
        self.entry_error, self.photo_error, self.photo_result = entry_error, photo_error, photo_result

    def write_entry(self, meal, now):
        if self.entry_error:
            raise relay.UpstreamError(self.entry_error)
        self.entries.append(meal)

    def upload_photo(self, meal):
        if self.photo_error:
            raise relay.UpstreamError(self.photo_error)
        self.photos.append(meal)
        return self.photo_result


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def call(r, fields=None, photo=None, token=TOKEN, method="POST", path="/v1/meals", ctype=None, length=None):
    body, form_ctype = form(GOOD if fields is None else fields, photo)
    headers = {"x-api-key": token, "content-type": ctype or form_ctype}
    headers["content-length"] = str(len(body) if length is None else length)
    reads = []

    def read(n):
        reads.append(n)
        return body[:n]

    status, out = r.handle(method, path, headers, read)
    return status, out, reads


class RelayTests(unittest.TestCase):
    def make(self, **kw):
        self.up = FakeUpstreams(**kw)
        self.clock = Clock()
        return relay.Relay(dict(ENV, RATE_PER_MINUTE="3", RATE_PER_HOUR="5", BAD_AUTH_PER_HOUR="2"), self.up, self.clock, lambda: NOW)

    def test_entry_only(self):
        status, out, _ = call(self.make())
        self.assertEqual((status, out), (200, {"ok": True, "entry_id": GOOD["entry_id"], "nocturne": "written", "photo": "none"}))
        meal = self.up.entries[0]
        self.assertEqual((meal["low"], meal["high"], meal["consumed_at"], meal["meal_name"]), (60, 80, NOW, "Meal"))

    def test_entry_and_photo(self):
        status, out, _ = call(self.make(), photo=JPEG)
        self.assertEqual((status, out["photo"]), (200, "uploaded"))
        self.assertEqual(self.up.photos[0]["photo"]["type"], "image/jpeg")

    def test_bad_token_reads_no_body(self):
        status, out, reads = call(self.make(), token="nope")
        self.assertEqual((status, reads), (401, []))
        self.assertEqual(self.up.entries, [])

    def test_bad_auth_budget_is_separate(self):
        r = self.make()
        self.assertEqual([call(r, token="x")[0] for _ in range(3)], [401, 401, 429])
        self.assertEqual(call(r)[0], 200)

    def test_rate_limits(self):
        r = self.make()
        self.assertEqual([call(r)[0] for _ in range(4)], [200, 200, 200, 429])
        self.clock.t += 61
        self.assertEqual([call(r)[0] for _ in range(3)], [200, 200, 429])  # hour budget of 5 spent
        self.clock.t += 3600
        self.assertEqual(call(r)[0], 200)

    def test_no_read_endpoints(self):
        r = self.make()
        self.assertEqual(call(r, method="GET")[0], 405)
        self.assertEqual(call(r, path="/v1/meals/x")[0], 404)
        self.assertEqual(r.handle("GET", "/healthz", {}, None), (200, {"ok": True}))

    def test_validation(self):
        r = self.make()
        cases = {
            "entry_id": ("short", 400),
            "description": ("", 400),
            "carbs_low": ("90", 400),
            "carbs_high": ("lots", 400),
            "consumed_at": ("2026-12-17T12:00:00Z", 400),
            "meal_name": ("x" * 51, 400),
        }
        for field, (value, want) in cases.items():
            with self.subTest(field=field):
                self.assertEqual(call(r, dict(GOOD, **{field: value}))[0], want)
                self.clock.t += 3601
        self.assertEqual(call(r, dict(GOOD, extra="1"))[0], 400)

    def test_consumed_at(self):
        r = self.make()
        status, _, _ = call(r, dict(GOOD, consumed_at="2026-12-20T13:30:00+02:00"))
        self.assertEqual(status, 200)
        self.assertEqual(self.up.entries[0]["consumed_at"], datetime(2026, 12, 20, 11, 30, tzinfo=timezone.utc))
        self.assertEqual(call(r, dict(GOOD, consumed_at="2026-12-20T12:00:00"))[0], 400)

    def test_photo_type_and_size(self):
        r = self.make()
        self.assertEqual(call(r, photo=b"GIF89a....")[0], 415)
        self.assertEqual(call(r, photo=b"\xff\xd8\xff" + b"x" * relay.MAX_PHOTO)[0], 413)
        self.clock.t += 61
        self.assertEqual(call(r, length=relay.MAX_BODY + 1)[0], 413)

    def test_not_multipart(self):
        self.assertEqual(call(self.make(), ctype="application/json")[0], 415)

    def test_upstream_errors_carry_no_body(self):
        status, out, _ = call(self.make(entry_error="nocturne returned 500"))
        self.assertEqual((status, out["error"]), (502, "nocturne returned 500"))
        status, out, _ = call(self.make(photo_error="immich returned 500"), photo=JPEG)
        self.assertEqual((status, out["nocturne"], out["photo"]), (502, "written", "failed"))

    def test_short_token_refused(self):
        with self.assertRaises(SystemExit):
            relay.Relay(dict(ENV, RELAY_TOKEN="short"), FakeUpstreams())


class PayloadTests(unittest.TestCase):
    def test_nocturne_import_never_counts_carbs(self):
        meal = relay.parse_meal(dict(GOOD, meal_name="Lunch"), {}, NOW)
        [entry] = relay.nocturne_import(meal, "claude-meals", NOW)
        self.assertEqual(entry["carbs"], 0)
        self.assertEqual(entry["food"]["carbs"], 0)
        self.assertEqual(entry["externalEntryId"], GOOD["entry_id"])
        self.assertEqual(entry["food"]["name"], GOOD["description"])
        self.assertIn("60-80 g", entry["servingDescription"])
        self.assertLessEqual(len(entry["servingDescription"]), 100)
        self.assertEqual(entry["consumedAt"], "2026-12-20T12:00:00Z")

    def test_photo_types(self):
        self.assertEqual(relay.photo_type(b"\x89PNG\r\n\x1a\nxx"), ("image/png", "png"))
        self.assertEqual(relay.photo_type(b"RIFF\0\0\0\0WEBPxx"), ("image/webp", "webp"))
        self.assertEqual(relay.photo_type(b"\0\0\0\x18ftypheicxx"), ("image/heic", "heic"))
        self.assertIsNone(relay.photo_type(b"<svg"))


def random_jpeg(size=2 * 1024 * 1024):
    """JPEG magic, every byte value, CR/LF runs and a fake boundary line, then random bytes."""
    head = b"\xff\xd8\xff" + bytes(range(256)) + b"\r\n\r\n--meal-relay-x\r\n" + b"\r" * 50 + b"\n" * 50
    return head + os.urandom(size - len(head))


class BinaryTests(unittest.TestCase):
    def test_multipart_round_trip(self):
        data = random_jpeg()
        body, ctype = form(GOOD, data)
        fields, files = relay.parse_multipart(ctype, body)
        self.assertEqual(fields, GOOD)
        self.assertEqual(hashlib.sha256(files["photo"][1]).digest(), hashlib.sha256(data).digest())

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

    def test_write_entry_request(self):
        up = relay.Upstreams(ENV, self.opener([(200, [{"id": "x"}])]))
        up.write_entry(relay.parse_meal(GOOD, {}, NOW), NOW)
        req = self.requests[0]
        self.assertEqual(req.full_url, "http://nocturne.health:8080/api/v4/connector-food-entries/import")
        self.assertEqual(req.get_header("Authorization"), "Bearer noc_secret")
        self.assertEqual(json.loads(req.data)[0]["connectorSource"], "claude-meals")

    def test_write_entry_empty_answer_fails(self):
        up = relay.Upstreams(ENV, self.opener([(200, [])]))
        with self.assertRaises(relay.UpstreamError):
            up.write_entry(relay.parse_meal(GOOD, {}, NOW), NOW)

    def test_error_body_is_not_passed_on(self):
        up = relay.Upstreams(ENV, self.opener([(500, None)]))
        with self.assertRaises(relay.UpstreamError) as ctx:
            up.write_entry(relay.parse_meal(GOOD, {}, NOW), NOW)
        self.assertEqual(str(ctx.exception), "nocturne returned 500")

    def test_upload_photo_round_trip(self):
        meal = relay.parse_meal(GOOD, {"photo": ("p.jpg", JPEG)}, NOW)
        up = relay.Upstreams(ENV, self.opener([(201, {"id": "a1", "status": "created"}), (200, [{"id": "a1", "success": True}])]))
        self.assertEqual(up.upload_photo(meal), "uploaded")
        upload, add = self.requests
        self.assertEqual(upload.full_url, "http://immich-main.media:2283/api/assets")
        self.assertEqual(upload.get_header("X-api-key"), "immich_secret")
        fields, files = relay.parse_multipart(upload.get_header("Content-type"), upload.data)
        self.assertEqual(fields["fileCreatedAt"], "2026-12-20T12:00:00Z")
        self.assertEqual(files["assetData"], ("meal-meal-20261220-1200.jpg", JPEG))
        self.assertEqual(add.full_url, f"http://immich-main.media:2283/api/albums/{ENV['IMMICH_ALBUM_ID']}/assets")
        self.assertEqual((add.get_method(), json.loads(add.data)), ("PUT", {"ids": ["a1"]}))

    def test_duplicate_photo_retry(self):
        meal = relay.parse_meal(GOOD, {"photo": ("p.jpg", JPEG)}, NOW)
        up = relay.Upstreams(ENV, self.opener([(200, {"id": "a1", "status": "duplicate"}), (200, [{"id": "a1", "success": False, "error": "duplicate"}])]))
        self.assertEqual(up.upload_photo(meal), "duplicate")

    def test_album_refusal_fails(self):
        meal = relay.parse_meal(GOOD, {"photo": ("p.jpg", JPEG)}, NOW)
        up = relay.Upstreams(ENV, self.opener([(201, {"id": "a1"}), (200, [{"id": "a1", "success": False, "error": "no_permission"}])]))
        with self.assertRaises(relay.UpstreamError):
            up.upload_photo(meal)


class HttpTests(unittest.TestCase):
    """The real server: headers, curl-style multipart, Authorization never reaching the relay."""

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
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, headers, body):
        req = urllib.request.Request(self.url + "/v1/meals", data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_post_with_photo(self):
        body, ctype = form(GOOD, JPEG)
        status, out = self.post({"x-api-key": TOKEN, "Content-Type": ctype, "Authorization": '{"cf-access-client-id":"a"}'}, body)
        self.assertEqual((status, out["photo"]), (200, "uploaded"))
        self.assertNotIn("authorization", self.seen[0])
        self.assertEqual(self.up.photos[0]["photo"]["data"], JPEG)

    def test_unauthorized(self):
        body, ctype = form(GOOD)
        self.assertEqual(self.post({"Content-Type": ctype}, body)[0], 401)

    def test_chunked_post_like_cloudflared(self):
        data = random_jpeg()
        body, ctype = form(GOOD, data)
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        chunks = (body[i : i + 65536] for i in range(0, len(body), 65536))
        conn.request("POST", "/v1/meals", body=chunks, headers={"x-api-key": TOKEN, "Content-Type": ctype}, encode_chunked=True)
        resp = conn.getresponse()
        out = json.loads(resp.read())
        conn.close()
        self.assertEqual((resp.status, out["photo"]), (200, "uploaded"))
        self.assertEqual(self.up.photos[0]["photo"]["data"], data)

    @unittest.skipUnless(shutil.which("curl"), "curl not installed")
    def test_real_curl_form(self):
        """The README's call: text with --form-string (-F splits values at ;), Expect: 100-continue above 1 MiB."""
        data = random_jpeg()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "meal.jpg")
            with open(path, "wb") as f:
                f.write(data)
            out = subprocess.run(
                ["curl", "-sS", "--fail-with-body", self.url + "/v1/meals",
                 "-H", 'Authorization: {"cf-access-client-id": "a", "cf-access-client-secret": "b"}',
                 "-H", f"x-api-key: {TOKEN}",
                 "--form-string", f"entry_id={GOOD['entry_id']}",
                 "--form-string", "description=Shakshuka, two eggs; one pita",
                 "--form-string", "carbs_low=45", "--form-string", "carbs_high=60",
                 "--form-string", "consumed_at=2026-12-20T13:03:00+02:00",
                 "--form-string", "meal_name=Lunch", "-F", f"photo=@{path}"],
                capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(json.loads(out.stdout)["photo"], "uploaded")
        meal = self.up.photos[0]
        self.assertEqual(meal["photo"]["data"], data)
        self.assertEqual((meal["description"], meal["meal_name"]), ("Shakshuka, two eggs; one pita", "Lunch"))
        self.assertNotIn("authorization", self.seen[0])

    def test_healthz(self):
        with urllib.request.urlopen(self.url + "/healthz", timeout=10) as r:
            self.assertEqual(json.loads(r.read()), {"ok": True})


if __name__ == "__main__":
    unittest.main()
