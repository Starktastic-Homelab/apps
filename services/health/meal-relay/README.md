# meal-relay

Files meals from the Duet diabetes channel without approval cards: Claude logs the food entry in Nocturne through a
claude.ai custom connector, and an iOS Shortcut sends the photo to Immich's Meals album. Write-only, behind a
Cloudflare Tunnel, Cloudflare Access and one relay token per door (ADR 0025). `manifests/relay.py` is
standard-library Python, mounted from a ConfigMap on the stock `python` image.

## Door 1: `POST /mcp`, the connector

An MCP server (Streamable HTTP, JSON answers, no sessions) with one tool, `log_meal`. There is no read tool.

| Argument | Rule |
|---|---|
| `entry_id` | required; 8-100 letters, digits, `.`, `_`, `:`, `-`; the same id updates the same entry |
| `description` | required; 1-500 characters |
| `carbs_low`, `carbs_high` | required; whole grams, `0 <= low <= high <= 400`; text only, never counted |
| `consumed_at` | optional; ISO 8601 with an offset, within the last 48 hours; default now |
| `meal_name` | optional; up to 50 characters; default `Meal` |

A refused or failed call comes back as a tool result with `isError: true` and a one-line reason; the upstream's own
answer is never passed on.

Add it in claude.ai under Settings → Connectors → Add custom connector:

- URL: `https://<relay-hostname>/mcp`
- Request headers (auth can't be edited later; to change a value, remove the connector and add it again):
  - `authorization`: `{"cf-access-client-id": "<id>", "cf-access-client-secret": "<secret>"}`, the Access service
    token as one JSON object
  - `x-api-key`: `MCP_TOKEN`
- Then set `log_meal` to Always allow, so a log raises no approval card, and enable the connector in the channel.

By hand:

```sh
curl -sS https://<relay-hostname>/mcp \
  -H 'Authorization: {"cf-access-client-id": "<id>", "cf-access-client-secret": "<secret>"}' \
  -H 'x-api-key: <MCP_TOKEN>' -H 'Content-Type: application/json' \
  -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'
```

## Door 2: `POST /v1/photos`, the Shortcut

multipart/form-data:

| Field | Rule |
|---|---|
| `photo` | required; one JPEG, PNG, HEIC or WebP file, up to 15 MiB |
| `taken_at` | optional; ISO 8601 with an offset, within the last 7 days; default now |

Answers: `{"ok": true, "photo": "uploaded" | "duplicate"}`, or `{"ok": false, "error": ...}` with 400, 401, 411,
413, 415, 429 or 502. Immich dedupes by checksum, so resending a photo is safe.

The Shortcut (Shortcuts app → +): Receive images from the Share Sheet (or Take Photo), then Get Contents of URL with
`https://<relay-hostname>/v1/photos`, method POST, headers `Authorization` (the same JSON as above) and `x-api-key`
(`PHOTO_TOKEN`), request body Form with a File field `photo` set to the image, then Show Result. Leave `taken_at`
out to stamp it now.

```sh
curl -sS https://<relay-hostname>/v1/photos \
  -H 'Authorization: {"cf-access-client-id": "<id>", "cf-access-client-secret": "<secret>"}' \
  -H 'x-api-key: <PHOTO_TOKEN>' \
  --form-string taken_at=2026-12-20T12:03:00+02:00 -F photo=@meal.jpg
```

Send text with `--form-string`: `-F` reads `;` in a value as the start of an option and `@` or `<` at the start as a
file to read.

## Limits

Per door: 6 writes a minute and 30 an hour (`log_meal` calls, photo uploads). Other MCP requests (initialize,
tools/list): 300 an hour. Failed tokens: 10 an hour, counted separately, so they can't use up the good budget.

## What it writes

- Nocturne, both keyed by `entry_id`, so a retry or correction updates them:
  - a connector food entry, source `claude-meals`: carbs at the midpoint of the estimate, the range in its serving
    text (`Claude estimate 45-60 g carbs`) and the description on a linked food record. A food entry never adds to
    carbs on board. When a pump carb entry lands within Nocturne's window and tolerances (30 minutes, 10 g or 20% by
    default), Nocturne suggests the match on the Meals page and in a notification; accepting it adds the food as a
    breakdown line under the pump's entry, whose grams stay as the pump recorded them.
  - a timeline note at the meal time (`Snack: <description> (Claude estimate 24-34 g carbs)`), so the meal shows on
    the chart at once, matched or not.
- Immich: the photo as the user `meals`, added to the Meals album (shared with Ben as viewer), never in Ben's library.

## Secrets

- `meal-relay-secret`: `MCP_TOKEN`, `PHOTO_TOKEN`, `NOCTURNE_TOKEN` (direct grant `meal-logging`) and
  `IMMICH_API_KEY` (user `meals`, key `meal-logging`). Read a door token with
  `kubectl -n health get secret meal-relay-secret -o jsonpath='{.data.MCP_TOKEN}' | base64 -d`.
- `meal-relay-tunnel`: `TUNNEL_TOKEN` for the Cloudflare Tunnel.

Rotation: seal a new value into the Secret (the pod restarts through Reloader), then re-add the connector or edit the
Shortcut. The relay refuses to start if the two door tokens are equal or shorter than 32 characters.

## Tests

```sh
cd services/health/meal-relay/manifests && python3 -m unittest test_relay -v
```
