# ADR 0022: Put ha-mcp behind basic auth at Traefik and one NetworkPolicy

- **Status:** Accepted
- **Date:** 2026-12-01

## Context

Home Assistant's own configuration (automations, helpers, entity settings, integration options) is edited in its UI and
is not in Git. `ha-mcp` (homeassistant-ai/ha-mcp) offers the same edits as MCP tools over Home Assistant's REST and
WebSocket API, so an MCP client (Claude Code on the workstation) can do the work without a browser. Ben chose to run
it in the cluster so its version is pinned in Git and Renovate tracks it.

The server holds a long-lived token of a Home Assistant administrator. Its HTTP mode, `ha-mcp-web`, checks one thing:
the URL path (`MCP_SECRET_PATH`). Upstream's `SECURITY.md` says any peer that can reach that path is trusted.

- Traefik's access log keeps `RequestPath`, and Loki keeps it for 30 days. Request headers are dropped (apps#1523).
- The admin gate (ADR 0014) answers a client without a session with a 302 to the login page. An MCP client cannot
  follow it. Authentik's header authentication would work, but the app password would have to pass the gate's
  Admins-only binding, and one credential would then open every gated `*.internal` host.
- ha-mcp's OIDC mode is labelled new upstream and is untested with Claude Code.
- The firewall source-NATs between VLANs, so client address lists on the internal entrypoint prove nothing.

## Decision

- `services/home-automation/ha-mcp` has no `ingress:` block. Its `manifests/` hold a hand-written IngressRoute for
  `ha-mcp.internal.starktastic.net` on `websec-int` with one middleware, `ha-mcp-basic-auth`: Traefik `basicAuth`
  against the SealedSecret of the same name, `removeHeader: true`. This is the repository's first `basicAuth`.
- `MCP_SECRET_PATH` is random and sealed in `ha-mcp-secret`, beside the Home Assistant token.
- One ingress-only NetworkPolicy, `ha-mcp-ingress`, admits Traefik and the `homepage-admin` pod (its `siteMonitor`
  reads `/healthz`). ADR 0008 still holds for everything else.
- The settings page is off (`HA_MCP_DISABLE_SETTINGS_UI`), secret redaction is on, and upstream's beta features and
  its policy-editing tool stay at their off defaults. Settings are the env values in `values.yaml`.
- The token belongs to a Home Assistant user made for this, `claude-mcp`, so its changes are named in the logbook.

## Rationale

- The basic-auth password travels in a header, which the access log drops, and it opens this one host only.
- The secret path alone is not a credential here, because it is logged. It is kept for the sources the NetworkPolicy
  cannot stop (below): they skip Traefik, so they skip basic auth too.
- The default `nfs-pv` volume holds ha-mcp's snapshots of what it is about to edit. They are plain files, so the NFS
  caveats of ADR 0017 for SQLite do not apply, and they are the only undo for config that is not in Git. The same
  directory gets ha-mcp's usage log (tool arguments and results) and any tool settings it has saved, which it reads
  at start: the env values are the whole configuration only while no such file exists.

## Consequences

- **Same-node bypass.** kube-router accepts node-local sources ahead of every policy (ADR 0013), so a hostNetwork pod
  on ha-mcp's node, Home Assistant included, reaches port 8086 without basic auth. Only the secret path stops it, and
  anyone who can read Traefik's or ha-mcp's logs in Loki, or Traefik's traces in Tempo, can read that path.
- **One user for reading and writing.** ha-mcp serves a read-only view at `<path>/readonly`. The split between the two
  is made in the client's permission rules, not at the edge.
- **Rotation.** Make a new path (it must start with `/`) and password, reseal both secrets with `scripts/seal.sh`
  (`ha-mcp-basic-auth` holds one key, `users`, with one htpasswd line), give the client the same values, and merge:
  Reloader restarts the pod. Deleting the `claude-mcp` user revokes the token at once.
- **Upkeep.** ha-mcp has its own `automerge: false` rule in `renovate.json` (Ben, 2026-12-09), so each release is a
  hand-merged Renovate PR, about every two weeks. Upstream supports only the current Home Assistant stable: do not let
  either pin fall far behind the other.
- ha-mcp's file and YAML tools need its custom component inside Home Assistant. It is not installed.
- Renaming the Application unselects the pod from the policy, as in ADR 0013.
