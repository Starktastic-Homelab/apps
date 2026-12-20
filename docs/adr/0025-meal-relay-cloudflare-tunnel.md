# ADR 0025: A write-only meal relay behind a Cloudflare Tunnel

- **Status:** Proposed
- **Date:** 2026-12-20

## Context

Ben logs meals with Claude in the Duet diabetes channel. Claude estimates the carbs from a photo, and one tap on
"Eating it" should file the meal in Nocturne (ADR 0023) with no approval cards. Routing each log through a
homelab-ws session was ruled out for the extra taps.

What the client can do decided the shape (checked 2026-12-20):

- A claude.ai custom connector sends static request headers (up to four; `authorization`, `x-api-key` and
  `x-auth-token` need no approval) from Anthropic's cloud over 443, and a tool set to Always allow raises no card.
  It carries no files.
- Claude's code sandbox can't reach the homelab from a Duet channel: its proxy refuses every host there, because the
  Default cloud environment's allowed domains reach standalone sessions only and a channel has no network setting of
  its own.

So the meal goes through a connector, which calls the homelab from the internet. Nocturne holds health data and may
not be reachable that way.

## Decision

- A small relay, `services/health/meal-relay`, with one write-only door: `POST /mcp`, an MCP server (Streamable
  HTTP, JSON answers, stateless) with one tool, `log_meal`, and no read tool. Answers carry ok/error and the caller's
  entry id, never upstream data. `GET /healthz` is for the kubelet. Standard-library Python from a ConfigMap on the
  stock python image, like seerr-telegram-bot.
- The entry is a Nocturne connector food entry (`/api/v4/connector-food-entries/import`, source `claude-meals`),
  keyed by the caller's fixed id, so a retry updates it. Its carbs are the midpoint of the estimate, with the range in
  its serving text. No food entry adds to carbs on board: only meal matching, its notifications and the food
  catalogue read them. When a pump carb entry lands within the tenant's window and tolerances
  (`MealMatchingService`, 30 minutes and 10 g or 20% by default), Nocturne suggests the match; accepting it adds a
  breakdown line under the pump's entry (`MealMatchLinker`) and leaves its grams alone. The description goes on a
  linked food record, since the entry's own text columns hold 50 and 100 characters. (The first version stored carbs
  0, which never matched and left the meal invisible in the UI.)
- A timeline note (`/api/v4/observations/notes`, data source `claude-meals`, sync identifier = the entry id) records
  the meal and the estimate on the chart at once. Notes upsert on that key, so a retry or correction updates it.
- The relay's Nocturne credential is a direct grant with `treatments.readwrite` and `food.readwrite` and 24-hour
  reads (Nocturne has no write-only scope).
- The only way in is a Cloudflare Tunnel, run by a `cloudflared` pod in the same app, with one public hostname
  (`meal-relay.starktastic.net`) routed to `http://meal-relay.health:8080`. No Traefik route.
- Two locks, checked independently:
  1. Cloudflare Access at the edge: a self-hosted application with a Service Auth policy for one service token,
     read from the `Authorization` header as a JSON object (`read_service_tokens_from_header`), since the connector
     can send only a few static headers. Requests without it never reach the tunnel.
  2. The relay's own token, `MCP_TOKEN`, in `x-api-key`, compared in constant time. The relay never reads
     `Authorization`.
- Rate limits in the relay: 6 writes a minute and 30 an hour; 300 other MCP requests an hour; and a separate budget of
  10 failed tokens an hour. A Cloudflare rate-limiting rule can be added at the edge.
- NetworkPolicies on both pods: only cloudflared reaches the relay; the relay reaches only Nocturne's API pod and
  DNS; cloudflared reaches only the relay, DNS and public addresses on 443 and 7844. These are the first egress
  policies in the cluster.

## Rationale

- The connector is the only path from a channel that needs no sandbox network access.
- A tunnel opens no port on the firewall and keeps the hostname off Traefik's public entrypoint and the admin gate's
  rules; Access stops unauthenticated traffic at Cloudflare.
- A purpose-built write-only relay, rather than proxying Nocturne, means a leaked credential can file junk meals,
  rate-limited, but can't read anything.
- The relay doesn't apply MCP's `Origin` check: it guards local servers against DNS rebinding, and here no browser
  holds the tokens.
- ADR 0008 declined a cluster-wide policy set; this is one service whose exposure changes the threat model, the case
  ADR 0022 already made for ha-mcp.
- Meal photos were dropped (2026-12-20). A second client, an iOS Shortcut uploading to an Immich album through a
  second door, would have kept them, but Ben judged them not worth the extra taps. The Immich user, key and album made
  for them were deleted.

## Consequences

- The connector's two header values live in claude.ai, stored encrypted and never shown to the model. Connector auth
  can't be edited, so a rotation means removing and re-adding the connector.
- Each meal adds one food record (source `claude-meals`) to Nocturne's food catalogue and one note to the timeline.
- A matched food entry shows the estimate's midpoint next to the pump's grams; the pump's value is the one that counts.
- A retry with the id of an entry Ben deleted in Nocturne brings it back as pending: the import treats a reported
  entry as evidence it exists.
- cloudflared forwards request bodies chunked over HTTP/1.1, so the relay decodes chunked bodies (same cap); the
  tunnel needs no `disableChunkedEncoding`.
- The tunnel and the Access application live in Cloudflare, outside git; the tunnel token is sealed as
  `meal-relay-tunnel`. On the LAN, an AdGuard rewrite (`meal-relay.starktastic.net` → `A`, meaning upstream) keeps
  the hostname off the internal wildcard that points `*.starktastic.net` at Traefik.
- Egress policies are new here: a Nocturne label change or a CoreDNS move breaks the relay until the policy follows.
