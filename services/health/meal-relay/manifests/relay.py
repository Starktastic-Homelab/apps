"""Write-only meal relay: food entries into Nocturne (ADR 0025).

One door, behind a Cloudflare Tunnel and a Cloudflare Access service token at the edge. The relay never reads the
`Authorization` header, which carries the Access token.

POST /mcp (token MCP_TOKEN in `x-api-key`): an MCP server (Streamable HTTP, JSON answers, stateless) for a claude.ai
custom connector. Its one tool, `log_meal`, writes one Nocturne connector food entry and one timeline note:
  entry_id     required  fixed id from the caller; a retry with the same id updates both records, never duplicates them
  description  required  what was eaten, up to 500 characters
  carbs_low    required  whole grams, the low end of the estimate
  carbs_high   required  whole grams, the high end of the estimate
  consumed_at  optional  ISO 8601 with an offset, within the last 48 hours; default now
  meal_name    optional  short label, up to 50 characters; default "Meal"
The entry's carbs are the midpoint of the estimate, with the range in its serving text. A connector food entry never
adds to carbs on board: Nocturne only suggests it as a match for a pump carb entry within its window and tolerances,
and accepting the match adds the food as a breakdown line under that entry without changing its grams. A timeline
note with the same id makes the meal visible on the chart at once; both writes upsert on the id.

Answers carry ok/error and the entry id only, never upstream data: there is no read tool.
GET /healthz is for the kubelet probes. Standard library only: it runs from a ConfigMap on the stock python image.
"""

import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_MCP_BODY = 64 * 1024
MAX_DESCRIPTION = 500  # Nocturne Food.Name
MAX_MEAL_NAME = 50  # Nocturne ConnectorFoodEntry.MealName
MAX_CARBS = 400
MEAL_WINDOW = timedelta(hours=48)
FUTURE_SKEW = timedelta(minutes=15)
ENTRY_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,99}$")
UPSTREAM_TIMEOUT = 30
MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SERVER_INFO = {"name": "meal-relay", "version": "2.1.0"}
LOG_MEAL_TOOL = {
    "name": "log_meal",
    "title": "Log a meal",
    "description": (
        "Write one meal to Nocturne as a food entry plus a timeline note, for the record only: it never adds to "
        "carbs on board, and Nocturne may suggest it as a match for the pump's carb entry. Call it once when Ben "
        "taps 'Eating it'. Use one fixed "
        "entry_id per meal; calling again with the same entry_id updates that meal instead of adding one. "
        "Write-only: it returns ok or an error, never data."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "entry_id": {
                "type": "string",
                "pattern": ENTRY_ID.pattern,
                "description": "Fixed id for this meal, e.g. meal-20261220T1203-shakshuka. Reuse it to correct the meal.",
            },
            "description": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_DESCRIPTION,
                "description": "What was eaten, with portions.",
            },
            "carbs_low": {
                "type": "integer",
                "minimum": 0,
                "maximum": MAX_CARBS,
                "description": "Low end of the carb estimate, grams.",
            },
            "carbs_high": {
                "type": "integer",
                "minimum": 0,
                "maximum": MAX_CARBS,
                "description": "High end of the carb estimate, grams.",
            },
            "consumed_at": {
                "type": "string",
                "description": "When it was eaten, ISO 8601 with a UTC offset, within the last 48 hours. Default: now.",
            },
            "meal_name": {
                "type": "string",
                "maxLength": MAX_MEAL_NAME,
                "description": "Short label such as Breakfast, Lunch, Dinner or Snack. Default: Meal.",
            },
        },
        "required": ["entry_id", "description", "carbs_low", "carbs_high"],
        "additionalProperties": False,
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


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


def parse_time(value, name, now, window):
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise Rejected(400, f"{name} must be ISO 8601") from None
    if when.tzinfo is None:
        raise Rejected(400, f"{name} needs a UTC offset")
    if not now - window <= when <= now + FUTURE_SKEW:
        raise Rejected(400, f"{name} must be within the last {int(window.total_seconds() // 3600)} hours")
    return when.astimezone(timezone.utc)


def parse_meal(args, now):
    """The validated tool arguments as a dict. Raises Rejected(400) with the first problem found."""
    if not isinstance(args, dict):
        raise Rejected(400, "arguments must be an object")
    unknown = set(args) - set(LOG_MEAL_TOOL["inputSchema"]["properties"])
    if unknown:
        raise Rejected(400, "unknown argument: " + ", ".join(sorted(unknown)))
    entry_id = args.get("entry_id")
    if not isinstance(entry_id, str) or not ENTRY_ID.match(entry_id):
        raise Rejected(400, "entry_id must be 8-100 characters of letters, digits and . _ : -")
    description = args.get("description")
    description = " ".join(description.split()) if isinstance(description, str) else ""
    if not description or len(description) > MAX_DESCRIPTION:
        raise Rejected(400, f"description must be 1-{MAX_DESCRIPTION} characters")
    low, high = args.get("carbs_low"), args.get("carbs_high")
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (low, high)):
        raise Rejected(400, "carbs_low and carbs_high must be whole grams")
    if not 0 <= low <= high <= MAX_CARBS:
        raise Rejected(400, f"need 0 <= carbs_low <= carbs_high <= {MAX_CARBS}")
    consumed = now
    if args.get("consumed_at") is not None:
        if not isinstance(args["consumed_at"], str):
            raise Rejected(400, "consumed_at must be ISO 8601")
        consumed = parse_time(args["consumed_at"], "consumed_at", now, MEAL_WINDOW)
    meal_name = args.get("meal_name")
    meal_name = (" ".join(meal_name.split()) if isinstance(meal_name, str) else "") or "Meal"
    if len(meal_name) > MAX_MEAL_NAME:
        raise Rejected(400, f"meal_name must be at most {MAX_MEAL_NAME} characters")
    return {
        "entry_id": entry_id,
        "description": description,
        "low": low,
        "high": high,
        "consumed_at": consumed.astimezone(timezone.utc),
        "meal_name": meal_name,
    }


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def midpoint(meal):
    """The middle of the estimate: whole grams when it is whole, else half grams."""
    total = meal["low"] + meal["high"]
    return total // 2 if total % 2 == 0 else total / 2


def note_text(meal):
    return f"{meal['meal_name']}: {meal['description']} (Claude estimate {meal['low']}-{meal['high']} g carbs)"


def nocturne_note(meal, source):
    """The body for POST /api/v4/observations/notes; it upserts on (dataSource, syncIdentifier)."""
    return {
        "timestamp": iso(meal["consumed_at"]),
        "dataSource": source,
        "syncIdentifier": meal["entry_id"],
        "app": "meal-relay",
        "eventType": "Note",
        "text": note_text(meal),
        "isAnnouncement": False,
    }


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
            # A food entry never adds to carbs on board; the midpoint only lets Nocturne suggest a match.
            "carbs": midpoint(meal),
            "protein": 0,
            "fat": 0,
            "energy": 0,
            "servings": 1,
            "servingDescription": f"Claude estimate {meal['low']}-{meal['high']} g carbs",
            "isTimeInferred": False,
            # The description lives on the linked food: the entry's own text columns are 50 and 100 characters.
            "food": {
                "externalId": meal["entry_id"],
                "name": meal["description"],
                "carbs": midpoint(meal),
                "protein": 0,
                "fat": 0,
                "energy": 0,
                "portion": 1,
                "unit": "serving",
            },
        }
    ]


class Upstreams:
    def __init__(self, env, opener=urllib.request.urlopen):
        self.nocturne_url = env["NOCTURNE_URL"].rstrip("/")
        self.nocturne_token = env["NOCTURNE_TOKEN"]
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
        _, note = self._call(
            "nocturne notes",
            "POST",
            f"{self.nocturne_url}/api/v4/observations/notes",
            {"Authorization": f"Bearer {self.nocturne_token}", "Content-Type": "application/json"},
            json.dumps(nocturne_note(meal, self.source)).encode(),
        )
        if not isinstance(note, dict) or not note.get("id"):
            raise UpstreamError("nocturne stored no note")

def rpc_error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def rpc_result(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def tool_result(text, ok, entry_id=None):
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": {"ok": ok, **({"entry_id": entry_id} if entry_id else {})},
        "isError": not ok,
    }


class Relay:
    def __init__(self, env, upstreams=None, clock=time.monotonic, now=lambda: datetime.now(timezone.utc)):
        self.tokens = {"/mcp": env["MCP_TOKEN"].encode()}
        if len(self.tokens["/mcp"]) < 32:
            raise SystemExit("MCP_TOKEN must be at least 32 characters")
        self.upstreams = upstreams or Upstreams(env)
        self.now = now
        per_minute, per_hour = int(env.get("RATE_PER_MINUTE", "6")), int(env.get("RATE_PER_HOUR", "30"))
        self.writes = {
            route: (Window(per_minute, 60, clock), Window(per_hour, 3600, clock)) for route in self.tokens
        }
        # Protocol chatter (initialize, tools/list) from a holder of the token: generous, but bounded.
        self.mcp_requests = Window(int(env.get("MCP_REQUESTS_PER_HOUR", "300")), 3600, clock)
        self.bad_auth = Window(int(env.get("BAD_AUTH_PER_HOUR", "10")), 3600, clock)
        self.write_lock = threading.Lock()

    def _write_budget(self, route):
        return all(w.allow() for w in self.writes[route])

    def handle(self, method, path, headers, read_body):
        """(status, JSON-able body or None). read_body(n, limit) returns n bytes, or the whole chunked body when n is
        None; it is called only once auth has passed, and raises Rejected on a malformed or oversized chunked body."""
        if method == "GET" and path == "/healthz":
            return 200, {"ok": True}
        if path not in self.tokens:
            return 404, {"ok": False, "error": "not found"}
        if method != "POST":
            # No SSE stream (GET /mcp) and no sessions (DELETE /mcp): every answer is one JSON body.
            return 405, {"ok": False, "error": "POST only"}
        given = (headers.get("x-api-key") or "").encode()
        if not hmac.compare_digest(given, self.tokens[path]):
            # Spend the failure budget first, so a flood of bad tokens can't use up the good requests' budget.
            if not self.bad_auth.allow():
                return 429, {"ok": False, "error": "too many failed attempts"}
            return 401, {"ok": False, "error": "unauthorized"}
        limit = MAX_MCP_BODY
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
            if length > limit:
                return 413, {"ok": False, "error": "body too large"}
        try:
            body = read_body(length, limit)
        except Rejected as r:
            return r.status, {"ok": False, "error": r.error}
        return self._mcp(body)

    def _mcp(self, body):
        if not self.mcp_requests.allow():
            return 429, rpc_error(None, -32000, "rate limited")
        try:
            msg = json.loads(body)
        except ValueError:
            return 400, rpc_error(None, -32700, "parse error")
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return 400, rpc_error(None, -32600, "invalid request (one JSON-RPC 2.0 message, no batches)")
        if "id" not in msg:
            return 202, None  # a notification (notifications/initialized and the like): nothing to answer
        rid, method, params = msg["id"], msg["method"], msg.get("params") or {}
        if method == "initialize":
            asked = params.get("protocolVersion") if isinstance(params, dict) else None
            return 200, rpc_result(
                rid,
                {
                    "protocolVersion": asked if asked in MCP_VERSIONS else MCP_VERSIONS[1],
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                    "instructions": "One write-only tool, log_meal: files a meal in Nocturne for the record.",
                },
            )
        if method == "ping":
            return 200, rpc_result(rid, {})
        if method == "tools/list":
            return 200, rpc_result(rid, {"tools": [LOG_MEAL_TOOL]})
        if method != "tools/call":
            return 200, rpc_error(rid, -32601, f"method not found: {method}")
        if not isinstance(params, dict) or params.get("name") != "log_meal":
            return 200, rpc_error(rid, -32602, "unknown tool")
        if not self._write_budget("/mcp"):
            return 200, rpc_result(rid, tool_result("Not logged: rate limited, try again in a minute.", False))
        now = self.now()
        try:
            meal = parse_meal(params.get("arguments"), now)
        except Rejected as r:
            return 200, rpc_result(rid, tool_result(f"Not logged: {r.error}.", False))
        with self.write_lock:
            try:
                self.upstreams.write_entry(meal, now)
            except UpstreamError as e:
                text = f"Not logged: {e}. Retrying with the same entry_id is safe."
                return 200, rpc_result(rid, tool_result(text, False, meal["entry_id"]))
        text = (
            f"Logged {meal['entry_id']}: {meal['meal_name']}, estimate {meal['low']}-{meal['high']} g, "
            "with a timeline note (not added to carbs on board)."
        )
        return 200, rpc_result(rid, tool_result(text, True, meal["entry_id"]))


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
            raise Rejected(413, "body too large")
        chunk = stream.read(size)
        if len(chunk) != size or stream.readline(1024) not in (b"\r\n", b"\n"):
            raise Rejected(400, "malformed chunked body")
        out.append(chunk)


def log_line(method, path, status, ms, body):
    """One line per request: route, status and outcome, never a token, header or upstream text."""
    detail = body if isinstance(body, dict) else {}
    result = detail.get("result")
    if isinstance(result, dict) and isinstance(result.get("structuredContent"), dict):
        detail = result["structuredContent"]
    elif isinstance(detail.get("error"), dict):  # JSON-RPC error
        detail = {"ok": False, "error": detail["error"].get("message")}
    return (
        f"{method} {path} {status} {ms}ms ok={detail.get('ok', '-')} entry={detail.get('entry_id', '-')}"
        f" error={detail.get('error', '-')}"
    )


def make_handler(relay):
    class Handler(BaseHTTPRequestHandler):
        server_version = "meal-relay"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def _read_body(self, length, limit):
            # cloudflared forwards bodies chunked over HTTP/1.1 unless the tunnel sets disableChunkedEncoding.
            return self.rfile.read(length) if length is not None else read_chunked(self.rfile, limit)

        def _serve(self):
            headers = {k.lower(): v for k, v in self.headers.items() if k.lower() != "authorization"}
            started = time.monotonic()
            path = self.path.split("?", 1)[0]
            status, body = relay.handle(self.command, path, headers, self._read_body)
            payload = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            # An unread body can't be reused on this connection.
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            if path != "/healthz":
                ms = int((time.monotonic() - started) * 1000)
                print(log_line(self.command, path, status, ms, body), flush=True)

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
