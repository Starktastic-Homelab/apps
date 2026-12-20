# meal-relay

Files meals from the Duet diabetes channel without approval cards: Claude logs each meal in Nocturne through a
claude.ai custom connector. Write-only, behind a Cloudflare Tunnel, Cloudflare Access and the relay's own token
(ADR 0025). `manifests/relay.py` is standard-library Python, mounted from a ConfigMap on the stock `python` image.

## `POST /mcp`, the connector

An MCP server (Streamable HTTP, JSON answers, no sessions) with one tool, `log_meal`. There is no read tool.

| Argument | Rule |
|---|---|
| `entry_id` | required; 8-100 letters, digits, `.`, `_`, `:`, `-`; the same id updates the same records |
| `description` | required; 1-500 characters |
| `carbs_low`, `carbs_high` | required; whole grams, `0 <= low <= high <= 400`; never added to carbs on board |
| `consumed_at` | optional; ISO 8601 with an offset, within the last 48 hours; default now |
| `meal_name` | optional; up to 50 characters; default `Meal` |

A refused or failed call comes back as a tool result with `isError: true` and a one-line reason; the upstream's own
answer is never passed on.

Add it in claude.ai under Settings → Connectors → Add custom connector:

- URL: `https://meal-relay.starktastic.net/mcp`
- Sign-in method API key, header `x-api-key`, value `MCP_TOKEN`. Under Other options, a request header
  `authorization` with the Access service token as one JSON object:
  `{"cf-access-client-id": "<id>", "cf-access-client-secret": "<secret>"}`. Auth can't be edited later; to change a
  value, remove the connector and add it again.
- Then set `log_meal` to Always allow, so a log raises no approval card, and enable the connector in the channel.

By hand:

```sh
curl -sS https://meal-relay.starktastic.net/mcp \
  -H 'Authorization: {"cf-access-client-id": "<id>", "cf-access-client-secret": "<secret>"}' \
  -H 'x-api-key: <MCP_TOKEN>' -H 'Content-Type: application/json' \
  -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'
```

## Limits

6 `log_meal` calls a minute and 30 an hour. Other MCP requests (initialize, tools/list): 300 an hour. Failed tokens:
10 an hour, counted separately, so they can't use up the good budget. Bodies are capped at 64 KiB.

## What it writes

Two Nocturne records, both keyed by `entry_id`, so a retry or correction updates them:

- a connector food entry, source `claude-meals`: carbs at the midpoint of the estimate, the range in its serving text
  (`Claude estimate 45-60 g carbs`) and the description on a linked food record. A food entry never adds to carbs on
  board. When a pump carb entry lands within Nocturne's window and tolerances (30 minutes, 10 g or 20% by default),
  Nocturne suggests the match on the Meals page and in a notification; accepting it adds the food as a breakdown line
  under the pump's entry, whose grams stay as the pump recorded them.
- a timeline note at the meal time (`Snack: <description> (Claude estimate 24-34 g carbs)`), so the meal shows on the
  chart at once, matched or not.

## Secrets

- `meal-relay-secret`: `MCP_TOKEN` and `NOCTURNE_TOKEN` (direct grant `meal-logging`). Read the connector token with
  `kubectl -n health get secret meal-relay-secret -o jsonpath='{.data.MCP_TOKEN}' | base64 -d`.
- `meal-relay-tunnel`: `TUNNEL_TOKEN` for the Cloudflare Tunnel.

Rotation: seal a new value into the Secret (the pod restarts through Reloader), then re-add the connector. The relay
refuses to start if `MCP_TOKEN` is shorter than 32 characters.

## Tests

```sh
cd services/health/meal-relay/manifests && python3 -m unittest test_relay -v
```
