# ADR 0025: A write-only meal relay behind a Cloudflare Tunnel

- **Status:** Proposed
- **Date:** 2026-12-20

## Context

Ben logs meals with Claude in the Duet diabetes channel. Claude estimates the carbs from a photo, and one tap on
"Eating it" should file the meal: a food entry in Nocturne (ADR 0023) and the photo in Immich, with no approval cards
and no further taps. Routing each log through a homelab-ws session was ruled out for the extra taps.

What the client can do decided the shape (checked 2026-12-20):

- A claude.ai custom connector can send static headers, but it carries no files, and Claude can't turn a photo it sees
  back into bytes for a tool call. So a connector can file the entry but never the photo.
- Claude's code sandbox in that channel holds the uploaded photo as a file (`/mnt/user-data/uploads/`) and runs bash
  without approval prompts. Its outbound proxy allows only the domains on the code-execution allowlist; by default it
  refused every host Ben tried.

So the sandbox calls the homelab over HTTPS itself, from the internet. Nocturne holds health data and Immich holds
Ben's photos; neither may be reachable that way.

## Decision

- A small relay, `services/health/meal-relay`, exposes one route: `POST /v1/meals` (multipart: entry fields plus an
  optional photo). There is no read route; answers carry ok/error and the caller's entry id, never upstream data.
  `GET /healthz` exists for the kubelet. Standard-library Python from a ConfigMap on the stock python image, like
  seerr-telegram-bot.
- The entry is a Nocturne connector food entry (`/api/v4/connector-food-entries/import`, source `claude-meals`),
  keyed by the caller's fixed id, so a retry updates it. Its carbs are 0 and the estimate range is text only, so it
  never counts toward carbs on board. Nocturne's meal matching pairs a food entry with a pump carb entry only within
  10 g or 20% and 30 minutes (`MealMatchingService.IsMatch`), so a carbs-0 entry stays a standalone food log and
  raises no match notification. The description goes on a linked food record, since the entry's own text columns hold
  50 and 100 characters.
- The photo is uploaded as the Immich user `meals` and added to its Meals album, shared with Ben as viewer, so it never
  lands in his library or timeline. Immich dedupes by checksum, so a retry re-adds the same asset.
- The relay's credentials are least privilege: a Nocturne direct grant with `treatments.readwrite` and
  `food.readwrite` and 24-hour reads (Nocturne has no write-only scope), and an Immich key with `asset.upload`,
  `album.read` and `albumAsset.create` only.
- The only way in is a Cloudflare Tunnel, run by a `cloudflared` pod in the same app, with one public hostname routed
  to `http://meal-relay.health:8080`. No Traefik route.
- Two locks, each checked independently:
  1. Cloudflare Access at the edge: a self-hosted application with a Service Auth policy for one service token,
     read from the `Authorization` header as a JSON object (`read_service_tokens_from_header`). Requests without it
     never reach the tunnel.
  2. The relay's own token in `x-api-key`, compared in constant time. The relay never reads `Authorization`.
- Rate limits in the relay: 6 a minute and 30 an hour for authenticated calls, and a separate budget of 10 failed
  tokens an hour, so a flood of bad tokens can't use up the good budget. A Cloudflare rate-limiting rule can be added
  at the edge.
- NetworkPolicies on both pods: only cloudflared reaches the relay; the relay reaches only Nocturne's API pod, Immich's
  server pod and DNS; cloudflared reaches only the relay, DNS and public addresses on 443 and 7844. These are the
  first egress policies in the cluster.

## Rationale

- The sandbox is the only client path that carries the photo in one tap; a connector plus a phone shortcut for the
  photo was the fallback (two more taps).
- A tunnel opens no port on the firewall and keeps the hostname off Traefik's public entrypoint and the admin gate's
  rules; Access stops unauthenticated traffic at Cloudflare.
- A purpose-built write-only relay, rather than proxying Nocturne or Immich, means a leaked credential can file junk
  meals and photos, rate-limited, but can't read either service.
- Two independent locks: one leaked secret alone gets nowhere. Both names (`authorization`, `x-api-key`) are also on
  the claude.ai connector header list, which keeps the connector route open.
- ADR 0008 declined a cluster-wide policy set; this is one service whose exposure changes the threat model, the case
  ADR 0022 already made for ha-mcp.

## Consequences

- Both tokens sit where the sandbox can read them (the Duet project's instructions), in plain text inside Claude.
  Rotation: a new service token in Cloudflare, or a new `RELAY_TOKEN` sealed into `meal-relay-secret`.
- The relay's hostname has to be on the code-execution allowlist of the Claude account behind the channel; until it
  is, the sandbox's proxy refuses it.
- Each meal adds one food record (source `claude-meals`) to Nocturne's food catalogue.
- A retry with the id of an entry Ben deleted in Nocturne brings it back as pending: the import treats a reported
  entry as evidence it exists.
- cloudflared forwards request bodies chunked over HTTP/1.1, so the relay decodes chunked bodies (same 16 MiB cap);
  the tunnel needs no `disableChunkedEncoding`.
- The tunnel token and the Access application live in Cloudflare, outside git; the tunnel token is sealed as
  `meal-relay-tunnel`.
- Egress policies are new here: a Nocturne or Immich label change, or a CoreDNS move, breaks the relay until the
  policy follows.
