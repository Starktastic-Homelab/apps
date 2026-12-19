"""Write-only meal relay: one food entry to Nocturne and, optionally, one photo to Immich.

Claude's code sandbox in the Duet diabetes channel calls it through a Cloudflare Tunnel, behind a Cloudflare Access
service token at the edge (ADR 0025). This server checks its own token in `x-api-key` and never reads the
`Authorization` header, which carries the Access token.

POST /v1/meals, multipart/form-data:
  entry_id     required  fixed id from the caller; a retry with the same id updates the entry, never duplicates it
  description  required  what was eaten, up to 500 characters
  carbs_low    required  whole grams, the low end of the estimate
  carbs_high   required  whole grams, the high end of the estimate
  consumed_at  optional  ISO 8601 with an offset, within the last 48 hours; default now
  meal_name    optional  short label, up to 50 characters; default "Meal"
  photo        optional  one JPEG, PNG, HEIC or WebP file, up to 15 MiB

The entry is a Nocturne connector food entry with carbs 0 (the estimate goes in the text only), so it never counts
toward carbs on board. Meal matching pairs entries with pump carb entries only within 10 g or 20%, so a carbs-0 entry
stays a standalone food log and raises no match notification. The photo is uploaded as the Immich
user `meals` and added to its Meals album, which is shared with Ben, so it never lands in his own library.

It answers ok/error and the entry id only, never upstream data: there is no read endpoint. GET /healthz is for the
kubelet probes. Standard library only: it runs from a ConfigMap on the stock python image.
"""

import email.parser
import email.policy
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 16 * 1024 * 1024
MAX_PHOTO = 15 * 1024 * 1024
MAX_DESCRIPTION = 500  # Nocturne Food.Name
MAX_MEAL_NAME = 50  # Nocturne ConnectorFoodEntry.MealName
MAX_CARBS = 400
PAST_WINDOW = timedelta(hours=48)
FUTURE_SKEW = timedelta(minutes=15)
ENTRY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,99}$")
UPSTREAM_TIMEOUT = 30
PHOTO_TYPES = (
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
)


def photo_type(data):
    """(content type, extension) by magic bytes, or None."""
    for magic, ctype, ext in PHOTO_TYPES:
        if data.startswith(magic):
            return ctype, ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"heim", b"heis"):
        return "image/heic", "heic"
    return None


class Rejected(Exception):
    def __init__(self, status, error):
        super().__init__(error)
        self.status, self.error = status, error


class UpstreamError(Exception):
    """An upstream call failed; the message names the service and status only, never its body."""


class Window:
    """At most `limit` events in any `seconds`-long window."""

    def __init__(self, limit, seconds, clock=time.monotonic):
        self.limit, self.seconds, self.clock = limit, seconds, clock
        self.events = deque()
        self.lock = threading.Lock()

    def allow(self):
        now = self.clock()
        with self.lock:
            while self.events and now - self.events[0] >= self.seconds:
                self.events.popleft()
            if len(self.events) >= self.limit:
                return False
            self.events.append(now)
            return True


def parse_multipart(content_type, body):
    """{name: str} fields and {name: (filename, bytes)} files. Raises Rejected on a malformed body."""
    if not content_type.lower().startswith("multipart/form-data") or "boundary=" not in content_type:
        raise Rejected(415, "multipart/form-data required")
    head = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace")
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + body)
    if not msg.is_multipart():
        raise Rejected(400, "malformed multipart body")
    fields, files = {}, {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name or name in fields or name in files:
            raise Rejected(400, "unnamed or repeated form field")
        data = part.get_payload(decode=True) or b""
        if part.get_filename() is not None:
            files[name] = (part.get_filename(), data)
        else:
            try:
                fields[name] = data.decode("utf-8").strip()
            except UnicodeDecodeError:
                raise Rejected(400, f"{name} is not UTF-8") from None
    return fields, files


def parse_meal(fields, files, now):
    """The validated meal as a dict. Raises Rejected with the first problem found."""
    unknown = set(fields) - {"entry_id", "description", "carbs_low", "carbs_high", "consumed_at", "meal_name"}
    unknown |= set(files) - {"photo"}
    if unknown:
        raise Rejected(400, "unknown field: " + ", ".join(sorted(unknown)))
    entry_id = fields.get("entry_id", "")
    if not ENTRY_ID.match(entry_id):
        raise Rejected(400, "entry_id must be 8-100 characters of letters, digits and . _ : -")
    description = " ".join(fields.get("description", "").split())
    if not description or len(description) > MAX_DESCRIPTION:
        raise Rejected(400, f"description must be 1-{MAX_DESCRIPTION} characters")
    try:
        low, high = int(fields.get("carbs_low", "")), int(fields.get("carbs_high", ""))
    except ValueError:
        raise Rejected(400, "carbs_low and carbs_high must be whole grams") from None
    if not 0 <= low <= high <= MAX_CARBS:
        raise Rejected(400, f"need 0 <= carbs_low <= carbs_high <= {MAX_CARBS}")
    consumed = now
    if fields.get("consumed_at"):
        try:
            consumed = datetime.fromisoformat(fields["consumed_at"].replace("Z", "+00:00"))
        except ValueError:
            raise Rejected(400, "consumed_at must be ISO 8601") from None
        if consumed.tzinfo is None:
            raise Rejected(400, "consumed_at needs a UTC offset")
        if not now - PAST_WINDOW <= consumed <= now + FUTURE_SKEW:
            raise Rejected(400, "consumed_at must be within the last 48 hours")
    meal_name = " ".join(fields.get("meal_name", "").split()) or "Meal"
    if len(meal_name) > MAX_MEAL_NAME:
        raise Rejected(400, f"meal_name must be at most {MAX_MEAL_NAME} characters")
    photo = None
    if "photo" in files:
        data = files["photo"][1]
        if not data:
            raise Rejected(400, "photo is empty")
        if len(data) > MAX_PHOTO:
            raise Rejected(413, "photo is over 15 MiB")
        kind = photo_type(data)
        if kind is None:
            raise Rejected(415, "photo must be JPEG, PNG, HEIC or WebP")
        photo = {"data": data, "type": kind[0], "ext": kind[1]}
    return {
        "entry_id": entry_id,
        "description": description,
        "low": low,
        "high": high,
        "consumed_at": consumed.astimezone(timezone.utc),
        "meal_name": meal_name,
        "photo": photo,
    }


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def nocturne_import(meal, source, now):
    """The one-element body for POST /api/v4/connector-food-entries/import."""
    return [
        {
            "connectorSource": source,
            "externalEntryId": meal["entry_id"],
            "externalFoodId": meal["entry_id"],
            "consumedAt": iso(meal["consumed_at"]),
            "loggedAt": iso(now),
            "mealName": meal["meal_name"],
            # Never counted: the estimate is text only (servingDescription, at most 100 characters).
            "carbs": 0,
            "protein": 0,
            "fat": 0,
            "energy": 0,
            "servings": 1,
            "servingDescription": f"Claude estimate {meal['low']}-{meal['high']} g carbs, not counted",
            "isTimeInferred": False,
            # The description lives on the linked food: the entry's own text columns are 50 and 100 characters.
            "food": {
                "externalId": meal["entry_id"],
                "name": meal["description"],
                "carbs": 0,
                "protein": 0,
                "fat": 0,
                "energy": 0,
                "portion": 1,
                "unit": "serving",
            },
        }
    ]


def multipart_body(fields, file_field, filename, ctype, data):
    boundary = "meal-relay-" + secrets.token_hex(16)
    out = []
    for name, value in fields.items():
        out.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    out.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n".encode()
    )
    out += [data, f"\r\n--{boundary}--\r\n".encode()]
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


class Upstreams:
    def __init__(self, env, opener=urllib.request.urlopen):
        self.nocturne_url = env["NOCTURNE_URL"].rstrip("/")
        self.nocturne_token = env["NOCTURNE_TOKEN"]
        self.immich_url = env["IMMICH_URL"].rstrip("/")
        self.immich_key = env["IMMICH_API_KEY"]
        self.album = env["IMMICH_ALBUM_ID"]
        self.source = env.get("CONNECTOR_SOURCE", "claude-meals")
        self.opener = opener

    def _call(self, service, method, url, headers, data):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self.opener(req, timeout=UPSTREAM_TIMEOUT) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            raise UpstreamError(f"{service} returned {e.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise UpstreamError(f"{service} unreachable ({type(e).__name__})") from None
        except ValueError:
            raise UpstreamError(f"{service} sent a non-JSON answer") from None

    def write_entry(self, meal, now):
        body = json.dumps(nocturne_import(meal, self.source, now)).encode()
        _, result = self._call(
            "nocturne",
            "POST",
            f"{self.nocturne_url}/api/v4/connector-food-entries/import",
            {"Authorization": f"Bearer {self.nocturne_token}", "Content-Type": "application/json"},
            body,
        )
        # The import skips an entry it can't key instead of failing, so an empty answer is a failure.
        if not isinstance(result, list) or len(result) != 1:
            raise UpstreamError("nocturne stored no entry")

    def upload_photo(self, meal):
        """'uploaded' or 'duplicate'. Immich dedupes by checksum, so a retry re-adds the same asset."""
        photo = meal["photo"]
        when = iso(meal["consumed_at"])
        body, ctype = multipart_body(
            {"fileCreatedAt": when, "fileModifiedAt": when, "filename": f"meal-{meal['entry_id']}.{photo['ext']}"},
            "assetData",
            f"meal-{meal['entry_id']}.{photo['ext']}",
            photo["type"],
            photo["data"],
        )
        status, asset = self._call(
            "immich",
            "POST",
            f"{self.immich_url}/assets",
            {"x-api-key": self.immich_key, "Content-Type": ctype},
            body,
        )
        if not isinstance(asset, dict) or not asset.get("id"):
            raise UpstreamError("immich returned no asset id")
        _, added = self._call(
            "immich",
            "PUT",
            f"{self.immich_url}/albums/{self.album}/assets",
            {"x-api-key": self.immich_key, "Content-Type": "application/json"},
            json.dumps({"ids": [asset["id"]]}).encode(),
        )
        item = added[0] if isinstance(added, list) and added else {}
        if not (item.get("success") or item.get("error") == "duplicate"):
            raise UpstreamError("immich did not add the photo to the album")
        return "duplicate" if status == 200 else "uploaded"


class Relay:
    def __init__(self, env, upstreams=None, clock=time.monotonic, now=lambda: datetime.now(timezone.utc)):
        self.token = env["RELAY_TOKEN"].encode()
        if len(self.token) < 32:
            raise SystemExit("RELAY_TOKEN must be at least 32 characters")
        self.upstreams = upstreams or Upstreams(env)
        self.now = now
        self.per_minute = Window(int(env.get("RATE_PER_MINUTE", "6")), 60, clock)
        self.per_hour = Window(int(env.get("RATE_PER_HOUR", "30")), 3600, clock)
        self.bad_auth = Window(int(env.get("BAD_AUTH_PER_HOUR", "10")), 3600, clock)
        self.write_lock = threading.Lock()

    def handle(self, method, path, headers, read_body):
        """(status, JSON-able dict). read_body(n) returns n bytes, or the whole chunked body when n is None; it is
        called only once auth has passed, and raises Rejected when a chunked body is malformed or too large."""
        if method == "GET" and path == "/healthz":
            return 200, {"ok": True}
        if path != "/v1/meals":
            return 404, {"ok": False, "error": "not found"}
        if method != "POST":
            return 405, {"ok": False, "error": "POST only"}
        given = (headers.get("x-api-key") or "").encode()
        if not hmac.compare_digest(given, self.token):
            # Spend the failure budget first, so a flood of bad tokens can't use up the good requests' budget.
            if not self.bad_auth.allow():
                return 429, {"ok": False, "error": "too many failed attempts"}
            return 401, {"ok": False, "error": "unauthorized"}
        if not (self.per_minute.allow() and self.per_hour.allow()):
            return 429, {"ok": False, "error": "rate limited"}
        # cloudflared forwards bodies chunked over HTTP/1.1 unless the tunnel sets disableChunkedEncoding.
        encoding = (headers.get("transfer-encoding") or "").strip().lower()
        if encoding and encoding != "chunked":
            return 400, {"ok": False, "error": "unsupported Transfer-Encoding"}
        length = None
        if not encoding:
            try:
                length = int(headers.get("content-length") or "-1")
            except ValueError:
                length = -1
            if length < 0:
                return 411, {"ok": False, "error": "Content-Length required"}
            if length > MAX_BODY:
                return 413, {"ok": False, "error": "body over 16 MiB"}
        now = self.now()
        try:
            fields, files = parse_multipart(headers.get("content-type") or "", read_body(length))
            meal = parse_meal(fields, files, now)
        except Rejected as r:
            return r.status, {"ok": False, "error": r.error}
        result = {"ok": True, "entry_id": meal["entry_id"], "nocturne": "written", "photo": "none"}
        with self.write_lock:
            try:
                self.upstreams.write_entry(meal, now)
            except UpstreamError as e:
                return 502, {"ok": False, "entry_id": meal["entry_id"], "error": str(e)}
            if meal["photo"]:
                try:
                    result["photo"] = self.upstreams.upload_photo(meal)
                except UpstreamError as e:
                    # The entry stands; retrying with the same entry_id and photo is safe.
                    return 502, {**result, "ok": False, "photo": "failed", "error": str(e)}
        return 200, result


def read_chunked(stream, limit):
    """A chunked request body, at most `limit` bytes. Raises Rejected on a malformed or oversized body."""
    out, total = [], 0
    while True:
        line = stream.readline(1024)
        if not line.endswith(b"\n"):
            raise Rejected(400, "malformed chunked body")
        try:
            size = int(line.split(b";", 1)[0].strip(), 16)
        except ValueError:
            raise Rejected(400, "malformed chunked body") from None
        if size < 0:
            raise Rejected(400, "malformed chunked body")
        if size == 0:
            while stream.readline(1024) not in (b"\r\n", b"\n", b""):
                pass  # trailers
            return b"".join(out)
        total += size
        if total > limit:
            raise Rejected(413, "body over 16 MiB")
        chunk = stream.read(size)
        if len(chunk) != size or stream.readline(1024) not in (b"\r\n", b"\n"):
            raise Rejected(400, "malformed chunked body")
        out.append(chunk)


def make_handler(relay):
    class Handler(BaseHTTPRequestHandler):
        server_version = "meal-relay"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def _serve(self):
            headers = {k.lower(): v for k, v in self.headers.items() if k.lower() != "authorization"}
            started = time.monotonic()
            status, body = relay.handle(self.command, self.path.split("?", 1)[0], headers, self._read_body)
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            # An unread body can't be reused on this connection.
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            if self.path != "/healthz":
                print(
                    f"{self.command} {self.path.split('?', 1)[0]} {status} {int((time.monotonic() - started) * 1000)}ms"
                    f" entry={body.get('entry_id', '-')} photo={body.get('photo', '-')} error={body.get('error', '-')}",
                    flush=True,
                )

        def _read_body(self, length):
            return self.rfile.read(length) if length is not None else read_chunked(self.rfile, MAX_BODY)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _serve

        def log_message(self, *args):
            pass  # _serve logs one line per request; the default would log the request line verbatim

    return Handler


def main():
    relay = Relay(os.environ)
    server = ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), make_handler(relay))
    server.daemon_threads = True
    print(f"meal-relay listening on {server.server_address[1]}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
