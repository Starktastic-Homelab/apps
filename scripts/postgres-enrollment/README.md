# PostgreSQL application enrollment sources

This directory is outside ApplicationSet discovery. It holds the generator
(`prepare.py`), the native runtime and Job template that the generator binds into
the PostgreSQL Application's enrollment ConfigMap, and the gate tests. The
step-by-step procedure is in the [operations guide](../../docs/operations/postgresql-enrollment.md#enroll-an-application).
Bootstrap is a separately approved one-time operation and is never mounted in the Sync Job.

## Contracts

`prepare.py` creates encrypted inputs once. The native `enroll.sh run` consumes
those inputs repeatedly; it never generates credentials. Declarations are stable
ID/database/role/mode bindings. Removing one retains SQL objects and the ledger.
Names use lower-case ASCII with a leading letter; SQL names allow digits and
underscores, IDs/credential keys also allow hyphens, maximum 63 characters.
Reserved PostgreSQL identities and duplicate bindings are rejected.

The maintenance database `postgres` contains the admin-only
`homelab_enrollment.enrollments` ledger. A separate, explicitly approved one-time
`bootstrap.sql` creates it transactionally while checking the expected physical
system identifier. It is deliberately absent from the ordinary ConfigMap/Job.
Normal enrollment rejects a missing, corrupt or differently owned registry, a
standby, or another physical server. Logical restore requires reviewed identity
rebinding. Enrollment does not restore lost data.

All declarations, catalogs and existing/adopted credentials are preflighted before
writes. A session advisory lock `(1346848082,1)` serializes cooperating enrollment
sessions, with a 30-second acquisition deadline. Each mutating session rechecks the
complete catalog and keeps the same maintenance connection through child schema
and authentication checks. Direct administrators are outside this lock contract.
The batch is not transactional across databases: a conflict appearing after
preflight can leave earlier completed entries intact.

New roles begin restricted and `NOLOGIN`. The role and provisioning ledger row
commit together. Native psql `\password` assigns SCRAM without plaintext SQL;
`CREATE DATABASE` then runs outside a transaction. A child connection restricts
new PUBLIC schema privileges. The final ready marker and `LOGIN` commit together.
Native authentication needs committed LOGIN. A later authentication-child failure
fails the Job but keeps completed ready/LOGIN; a retry never resets that credential.
Writers must wait for Job/acceptance success, not simply LOGIN or the ready row.
Schema/setup child failure keeps provisioning/NOLOGIN.

Interrupted provisioning resumes the recorded names/owner; missing recorded roles,
unexpected LOGIN or wrong database ownership fail. Ready databases are never
recreated. Canonical authentication failure never resets an established password.

Explicit `adopt` requires existing compatible roles/databases and the verified
current password. It writes only the ledger; legacy memberships, grants, schema
owners, extensions and data remain unchanged. Elevated memberships are rejected.
New databases revoke PUBLIC database/schema access. This does not tighten legacy
server-wide access silently. Applications own their migrations and extensions.
Password rotation, renaming, ownership transfer and deletion require separate work.

## Prepare encrypted inputs

Requires Python3, PyYAML and the existing `scripts/seal.sh` tools/certificate
(kubectl client dry-run and kubeseal). No SQL or Kubernetes apply occurs.

```sh
python3 scripts/postgres-enrollment/prepare.py new \
  --config /private/enrollment/config.json \
  --id example --database example --role example \
  --password-key example-password \
  --app-namespace media --app-secret example-db-secret \
  --app-password-key password --app-url-key database-url \
  --output-dir /private/enrollment/example-bundle
```

For subsequent entries, pass the existing encrypted aggregate with
`--aggregate-secret PATH`; it must contain every prior declared credential key.
Use `--app-sealed-secret PATH` to retain unrelated application encrypted keys and
metadata. Both inputs must match exact name/namespace and strict sealing scope.
An omitted Secret template type uses the native `Opaque` default; explicit
non-`Opaque` types and null or empty types are rejected.
Existing target keys are refused rather than overwritten. Application inputs
cannot target databases/postgres-admin-secret or databases/postgres-enrollment-credentials. `adopt` uses the same
arguments and reads the exact current password from stdin (no trailing newline).
Passwords support quotes, spaces, backslashes, dollar signs, backticks and UTF-8;
empty, NUL/CR/LF or values over 4096 bytes are rejected before writes/publication.
Never place passwords in command arguments or shell tracing.

The private bundle contains updated config, a ConfigMap, a generation-specific
enrollment Job and two SealedSecrets. Each run adds one entry; for several, pass the
previous bundle's `config.json`, `enrollment-secret.yaml` and `application-secret.yaml`
to the next run and publish only the last bundle. After Prettier, its files replace
the published ones with a diff limited to what changed; `tests/test_completion_gate.py`
checks that the published ConfigMap is a fresh render of its inputs.
Only ciphertext and non-secret declarations are published. Plaintext flows through
private subprocess stdin, with no plaintext temporary files. Both sealing operations
finish before exclusive output creation; retries refuse an existing output/config
binding. A successful preparation is one-time; a successful SQL retry is idempotent.
Review bundle paths/metadata before any separately approved source integration.

## Consumer completion gate

The script lives once, in
`infrastructure/base-configs/files/postgres-enrollment/completion_gate.py`;
base-configs renders it as the `postgres-completion-gate` ConfigMap in every
namespace listed in `templates/postgres-completion-gate.yaml`. The enrollment
ConfigMap keeps its own hash-bound copy; `tests/test_completion_gate.py` checks
both and that every consumer namespace is listed. The PostgreSQL Application's
`enrollment-completion-roles.yaml` holds the two reader Roles. Each permits only
GET of one named object: `argocd/applications/postgres` and
`databases/configmaps/postgres-enrollment-config`. Consumers cannot read Kubernetes
Secrets through the API, list/watch objects, modify resources or use administrator
credentials. Multi-namespace resources require reviewed Argo project permissions.

The same template renders a `postgres-completion` ServiceAccount (token automount
off) in each of those namespaces and binds them, in both `argocd` and `databases`,
to `postgres-enrollment-completion-reader` (`postgres-completion-consumers`).
crowdsec and grafana keep the account their chart runs as, listed in
`$chartAccounts`. The ConfigMaps carry `reloader.stakater.com/ignore`: only init
containers read the script, at start, so a gate change restarts no running consumer.
App-template consumers take the account, the `enrollment` init container and both
gate volumes from `templates/postgres-consumer.yaml`; pgadmin, crowdsec and grafana
carry the init inline. Do not mount `/gate-api` or its volume in the main app:
the projected token is confined to the Python init. Consumers do not check their
own database login; an app with a wrong credential fails on its own when it
connects. The main app receives its ordinary app credentials through its existing
configuration. The init runs as UID 1001 without privilege escalation, writable
root filesystem or capabilities.

Preparation fingerprints the declared config, native runtime, gate protocol/code,
the Job template without its image, and a digest of aggregate **ciphertext**, never a password hash.
The ConfigMap records the full generation; the Job name uses its first 128 bits.
Publish the ConfigMap, generated Job and encrypted aggregate as a matching bundle.
Changing any of those inputs requires regenerating the ConfigMap/Job from the
existing ciphertext without resealing or resetting credentials. The low-level
`render_configmap(config, encrypted_data)` supports that operation; omitting
ciphertext produces only a SQL-fixture ConfigMap that the gate deliberately rejects.
Secret-only updates outside this matching-bundle contract are unsupported. Retain
removed entries' ciphertext and SQL objects under the existing retention contract.

The Python init brackets the Application read with two ConfigMap reads and rejects
changes in UID, resourceVersion or data. It requires every ID/database/role triple
the Pod passes (`--id/--database/--role`, repeated together, one or more) to be declared,
a verified generation, no active operation, Healthy/Synced status and a Succeeded
full sync containing that exact successful Sync Job hook. An unrelated Git commit
with unchanged enrollment inputs keeps that acceptance valid; Argo need not rerun
an already-Synced application just to advance its recorded operation revision. A selective or apply-only sync cannot serve as acceptance. Run a
**full hook sync** to recover; no retained successful Job object or SQL acceptance
schema is added. Authentication-child failure after ready/LOGIN remains blocked
because the Argo hook failed, even when login would already work.

Missing metadata, RBAC denial, unavailable TLS/API access or stale acceptance keeps
fresh Pods waiting. The init polls every 5 seconds for 600 seconds (plus bounded
in-flight 10-second API requests), then fails so kubelet can retry. Existing running
Pods continue. This is startup verification of an observed generation, not a
continuous SQL reconciler or an atomic lock on future configuration changes.
This source is regression-tested and the native consumer ordering, failed-child
and fresh-metadata retained-disk rebuild checks passed in the
[disposable qualification](../../docs/operations/postgresql-enrollment-qualification.md).

## Native runtime

Mount `/config/config.json`, the three non-bootstrap scripts under `/scripts`,
admin key `/credentials/admin/postgres-password` and app keys under
`/credentials/apps`. Supply only PGHOST/PGPORT/PGUSER=postgres/PGDATABASE=postgres
as environment. `job.yaml` is the bounded, nonroot native client template; deploy
the matching generated `enrollment-job.yaml`, never the fixed-name template.

Local SQL qualification is distinct from the completed disposable Argo/Sealed
Secrets and retained-disk rebuild qualification. Sync hooks do not run during selective sync. Keep
failed Job evidence; retries require full PostgreSQL Application sync. Controller
consumers sharing the PostgreSQL rollout group need explicit writer gating.

See the [design](../../docs/superpowers/specs/2026-10-10-postgresql-enrollment-design.md)
and [plan](../../docs/superpowers/plans/2026-10-10-postgresql-enrollment.md).
