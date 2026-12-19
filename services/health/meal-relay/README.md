# meal-relay

Files a meal from Claude's code sandbox in the Duet diabetes channel: one food entry in Nocturne and, optionally, the
photo in Immich's Meals album. Write-only, behind a Cloudflare Tunnel, Cloudflare Access and its own token (ADR 0025).
`manifests/relay.py` is standard-library Python, mounted from a ConfigMap on the stock `python` image.

## The call

```sh
curl -sS https://<relay-hostname>/v1/meals \
  -H 'Authorization: {"cf-access-client-id": "<id>", "cf-access-client-secret": "<secret>"}' \
  -H 'x-api-key: <RELAY_TOKEN>' \
  --form-string entry_id=meal-20261220T1203-shakshuka \
  --form-string 'description=Shakshuka, two eggs; one pita' \
  --form-string carbs_low=45 --form-string carbs_high=60 \
  --form-string consumed_at=2026-12-20T12:03:00+02:00 \
  --form-string meal_name=Lunch \
  -F photo=@/mnt/user-data/uploads/<file>.jpg
```

Send text with `--form-string`: `-F` reads `;` in a value as the start of an option and cuts the value there, and
`@` or `<` at the start as a file to read.

| Field | Rule |
|---|---|
| `entry_id` | required; 8-100 letters, digits, `.`, `_`, `:`, `-`; the same id updates the same entry |
| `description` | required; 1-500 characters |
| `carbs_low`, `carbs_high` | required; whole grams, `0 <= low <= high <= 400`; text only, never counted |
| `consumed_at` | optional; ISO 8601 with an offset, within the last 48 hours; default now |
| `meal_name` | optional; up to 50 characters; default `Meal` |
| `photo` | optional; one JPEG, PNG, HEIC or WebP, up to 15 MiB |

Answers are JSON: `{"ok": true, "entry_id": ..., "nocturne": "written", "photo": "uploaded" | "duplicate" | "none"}`,
or `{"ok": false, "error": ...}` with 400, 401, 411, 413, 415, 429 or 502. A 502 after `"nocturne": "written"` means
only the photo failed; repeat the call with the same `entry_id` and photo. Nothing else is served.

Limits: 6 calls a minute and 30 an hour; 10 failed tokens an hour, counted separately.

## What it writes

- Nocturne: a connector food entry, source `claude-meals`, keyed by `entry_id`, carbs 0, the estimate in its serving
  text (`Claude estimate 45-60 g carbs, not counted`) and the description on a linked food record. Nocturne's meal
  matching pairs entries with pump carb entries only within 10 g or 20%, so these stay standalone food logs and
  raise no match notification.
- Immich: the photo as the user `meals`, added to the Meals album (shared with Ben as viewer).

## Secrets

- `meal-relay-secret`: `RELAY_TOKEN`, `NOCTURNE_TOKEN` (direct grant `meal-logging`) and `IMMICH_API_KEY` (user
  `meals`, key `meal-logging`). Read `RELAY_TOKEN` with
  `kubectl -n health get secret meal-relay-secret -o jsonpath='{.data.RELAY_TOKEN}' | base64 -d`.
- `meal-relay-tunnel`: `TUNNEL_TOKEN` for the Cloudflare Tunnel.

## Tests

```sh
cd services/health/meal-relay/manifests && python3 -m unittest test_relay -v
```
