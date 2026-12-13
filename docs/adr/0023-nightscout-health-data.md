# ADR 0023: Keep Nightscout health data internal, with MongoDB inside the pod

- **Status:** Proposed
- **Date:** 2026-12-13

## Context

Ben wants his CGM readings (Dexcom G7, through Dexcom Share) and later his pump data (Tandem Source) in the cluster,
for alerts through ntfy and trends in Grafana. Nightscout is the usual home for that data. It is health data about
one person, and Nightscout stores it in MongoDB only: there is no maintained Postgres backend, and FerretDB needs the
DocumentDB extension that the shared Postgres does not have.

## Decision

- Nightscout runs in its own namespace, `health` (`services/health/nightscout`), on the internal domain only, behind
  the admin gate (ADR 0014). Nothing is on the household Homepage (ADR 0018); homepage-admin has a plain tile.
  base-configs owns the `health` Namespace (never pruned), because it renders the retained claim into it.
- Nightscout's own auth stays on: `AUTH_DEFAULT_ROLES=denied` and an API secret in the SealedSecret
  `nightscout-secret`, beside the Dexcom Share sign-in. ADR 0008 means any pod can reach the Service, so the gate alone
  is not enough. Later in-cluster readers and writers get their own Nightscout tokens.
- MongoDB is a second container in the Nightscout pod, bound to 127.0.0.1. It has no Service and no password, and no
  other pod can reach it.
- MongoDB's data is the `origin: new` retained volume `nightscout-mongodb` (ADR 0017), through the one-flag guard
  (`retained:` in `app.yaml`). It is backed up with the other retained volumes; MongoDB's journal keeps those
  crash-consistent copies restorable. There is no separate dump.
- Renovate never merges Nightscout or MongoDB by itself.

## Rationale

MongoDB in the pod removes a network path and a credential instead of guarding them. A separate MongoDB app would need
a Service, a password and a NetworkPolicy to reach the same place. A `mongodump` CronJob would need that Service too,
and the readings also stay in Dexcom's and Tandem's own clouds.

## Consequences

- Nightscout and MongoDB restart together, and the pod is single-replica on a ReadWriteOncePod claim (Recreate).
- Restores are volume restores (ADR 0017 runbooks), not logical dumps.
- A MongoDB update can raise its on-disk format, so each one is read before merging.
