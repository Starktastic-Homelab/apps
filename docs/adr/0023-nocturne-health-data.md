# ADR 0023: Keep Nocturne health data internal, on enrolled roles in the shared Postgres

- **Status:** Proposed
- **Date:** 2026-12-13

## Context

Ben wants his CGM readings (Dexcom G7, through Dexcom Share) and his pump data (Tandem t:slim X2, through Tandem Source)
in the cluster, with alerts through ntfy and time-in-range reports. Nocturne, a rewrite of Nightscout, has connectors
for both, its own alert rules and reports. It is health data about one person.

Nocturne stores everything in PostgreSQL with row level security and needs three roles on one database:
`nocturne_migrator` owns the database and every table (Nocturne checks that name at startup), `nocturne_app` is the
API's runtime role and `nocturne_web` holds the web app's chat-bot state. All three must be NOSUPERUSER NOBYPASSRLS, and
the migrator and app roles must differ. Upstream creates them with a superuser script
(`docs/postgres/bootstrap-roles.sql`) and tests on PostgreSQL 17.

## Decision

- Nocturne runs in its own namespace, `health` (`services/health/nocturne`), on the internal domain only, behind the
  admin gate (ADR 0014). Nothing is on the household Homepage (ADR 0018); homepage-admin has a plain tile. base-configs
  owns the `health` Namespace (never pruned), because it renders the enrollment completion gate ConfigMap into it.
- Nocturne's own sign-in stays on and is linked to Authentik over OIDC. ADR 0008 means any pod can reach its Services,
  so the gate alone is not enough.
- The database lives on the shared PostgreSQL, through PostgreSQL enrollment, as three entries: `nocturne` (role
  `nocturne_migrator`, database `nocturne`), `nocturne-app` (role `nocturne_app`, database `nocturne_app`) and
  `nocturne-web` (role `nocturne_web`, database `nocturne_web`). An entry is one role and the database it owns, so the
  app and web roles each own an empty database that nothing uses. Enrollment's roles are already NOSUPERUSER NOBYPASSRLS
  NOCREATEROLE.
- An init container in the API pod, running as the owner `nocturne_migrator`, grants `nocturne_app` and `nocturne_web`
  what upstream's script grants them on the database `nocturne` (CONNECT, schema USAGE, CREATE for web, table and
  sequence CRUD for app through default privileges). It is idempotent and runs on every API start after the three
  completion gates.
- The API runs as one pod (Recreate), as upstream requires. The web app runs one replica (Socket.IO needs session
  affinity above one).
- Renovate never merges Nocturne by itself.

## Rationale

The shared PostgreSQL is already dumped nightly by pg-backup, so Nocturne needs no new storage and no backup of its own.
Enrollment keeps every credential generated and sealed by the same tooling as the other consumers and needs no superuser
step outside Git. A separate PostgreSQL 17 would match upstream's tested version and keep health data on its own server,
but it would need a retained volume, its own dump job and its own upgrades.

## Consequences

- Nocturne runs on PostgreSQL 18.7, which upstream has not tested.
- The databases `nocturne_app` and `nocturne_web` stay empty; removing an enrollment entry keeps its role and database
  (enrollment retention), so they are permanent until removed by hand.
- Nocturne's migrations only go forward (since 0.3.1). A bad update is undone by restoring the database `nocturne` from
  the nightly `pg_dumpall`, so each update is read before merging.
- Nocturne's alerts are not a medical device; the Dexcom app's own alerts stay on.
