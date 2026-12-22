# PostgreSQL enrollment operations

The retained synthetic `pg-enrollment-pilot` canary's SQL database and role are
`homelab_enrollment_pilot`; PostgreSQL reserves role names beginning with `pg_`.
Existing application databases and credentials are not adopted or changed by
enrollment preparation. PostgreSQL remains on its current retained NFS volume,
chart and Pod template.

The `autobrr` declaration prepares a new empty database and restricted role with
the same name. Its password is sealed once in the aggregate's `autobrr-password`
key and in `media/autobrr-postgres-secret` under `password`. The latter Secret is
reserved for later conversion and is unused by the current Autobrr deployment.
Autobrr keeps its existing configuration, Pod template and retained NFS claim;
this stage does not read or convert its SQLite data. After the user merges the
preparation PR, verify full-hook acceptance (including the hook's own login
check), ownership/grants and a full-sync retry, preserving the pilot and existing consumers.

The expected physical system identifier is `7584099661242523698`. Installation
requires the separately approved one-time bootstrap of the admin-only
`homelab_enrollment.enrollments` registry in the maintenance database `postgres`.
Bootstrap is not part of Git reconciliation. Never bootstrap again because a
new cluster cannot find the registry: confirm the retained data and resolve the
failure. Normal enrollment refuses a missing registry or different server.

## Canonical inputs

The PostgreSQL Application owns the generated enrollment ConfigMap,
generation-specific Sync Job, encrypted aggregate credential and two named
read-only completion Roles. The canonical declaration lives in `config.json`
inside `infrastructure/controllers/databases/postgres/manifests/enrollment-configmap.yaml`.
Runtime scripts, Job template and ciphertext fingerprint are one matching bundle;
rebuilds and hook retries do not generate or reseal passwords.

New entries come from the [preparation helper](../../scripts/postgres-enrollment/README.md),
starting with the current config and encrypted aggregate; see
[Enroll an application](#enroll-an-application). Preserve prior ciphertext and
unrelated application Secret keys. Runtime/gate/Job-template changes require
regenerating the matching ConfigMap and Job from existing ciphertext. Do not patch
only one input. The Job's client image is the exception: it is not fingerprinted, so
a bump only moves the same tag in `job.yaml` and `enrollment-job.yaml`.

Existing databases require a separate `adopt` review, complete privilege and
application inventory, and their verified current credential. Adoption preserves
their password, data and grants. Rotation, renaming, ownership transfer, SQL
deletion, application converters and PostgreSQL's NFS-to-CSI move are separate.

## Enroll an application

Paths are relative to the repository root; keep `/private/...` outside it.
Nocturne (`services/health/nocturne`, three entries in one app Secret) is a worked example.

1. Extract the live declaration:

   ```sh
   python3 -c 'import sys, yaml; sys.stdout.write(yaml.safe_load(open(sys.argv[1]))["data"]["config.json"])' \
     infrastructure/controllers/databases/postgres/manifests/enrollment-configmap.yaml \
     > /private/enrollment/config.json
   ```

2. Run `prepare.py new` once per entry
   ([arguments](../../scripts/postgres-enrollment/README.md#prepare-encrypted-inputs)), with
   `--aggregate-secret infrastructure/controllers/databases/postgres/manifests/enrollment-secret.yaml`
   (and `--app-sealed-secret` if the app Secret already exists). For each further entry,
   chain the previous bundle: `--config <bundle>/config.json`,
   `--aggregate-secret <bundle>/enrollment-secret.yaml` and, for the same app Secret,
   `--app-sealed-secret <bundle>/application-secret.yaml`. Only the last bundle is published.
3. Copy that bundle's `enrollment-configmap.yaml`, `enrollment-job.yaml` and
   `enrollment-secret.yaml` over the files of the same name in
   `infrastructure/controllers/databases/postgres/manifests/`, and its
   `application-secret.yaml` into the app's `manifests/` (for example `postgres-secret.yaml`;
   the app needs `manifests: true`). Run Prettier on them (`pre-commit run --files ...` or `npx prettier@3.10.2 --write ...`);
   the diff then shows only what the bundle changed.
4. Add the app's namespace to `$namespaces` in
   `infrastructure/base-configs/templates/postgres-completion-gate.yaml` if it isn't there.
   base-configs then renders the gate ConfigMap and the `postgres-completion` ServiceAccount
   there and binds it to the reader Roles.
5. Wire the gate. An app-template app with controller `main` adds
   `templates/postgres-consumer.yaml` to `commonValuesExtras`, which sets the ServiceAccount,
   turns the Pod's token off and adds the `enrollment` init. The app gives that init its
   `--id/--database/--role` args (plus `dependsOn` after its other inits), repeating the three
   for each further enrollment the Pod needs (prowlarr, nocturne). Other charts
   copy the inline init and volumes from pgadmin and run as `postgres-completion`, or, to
   keep the chart's own ServiceAccount, add it to `$chartAccounts` (crowdsec, grafana).
6. Run `python3 -m unittest discover -s scripts/postgres-enrollment/tests -v` and
   render the app. After merge, the PostgreSQL Application needs a full sync (see
   below); the app's fresh Pods wait at the gate until its hook succeeds.

## Acceptance and recovery

Run a **full PostgreSQL Application sync**. Selective or apply-only sync is not
enrollment acceptance. The Sync hook runs after server health; successful hooks
are cleaned up, failed hooks retain evidence. A failed PostgreSQL hook can hold
later services-phase Argo rollouts. Existing application Pods continue running.

New consumers require current successful full-hook acceptance. They do not
check their own database login: an application with a wrong credential fails on
its own when it connects. The API token is confined to the acceptance init; the
main application receives only its own database credential. Missing/stale Argo
metadata, unavailable API or denied reads keeps fresh Pods waiting. Existing
running Pods do not continuously recheck acceptance.

The services-phase canary has no ingress, Service or PVC. It writes one fixed-key
sentinel only after the acceptance init, verifies the same payload on every start,
and never overwrites a mismatch. Its readiness marker confirms that startup
verification completed; it is not a continuous PostgreSQL availability monitor.
Keep the declaration, encrypted credentials and sentinel for future rebuilds.

If a hook fails, inspect its sanitized logs and current input generation, resolve
the cause, and retry a full sync. A hook login failure never resets an
established password or recreates a database. Stop and inspect durable receipts
before retrying an uncertain bootstrap outcome. Removing declarations or
reverting manifests does not drop SQL objects or the ledger; any such deletion
requires separate approval.

The [disposable qualification record](postgresql-enrollment-qualification.md)
establishes the tested lifecycle and limits. Activation receipts are preserved on
VM300 under
`/var/lib/homelab-maintenance/operations/pg-enrollment-production-pilot/receipts/`.
Source delivery, registry bootstrap and successful live pilot rollout are distinct
milestones; a green PR alone does not establish the latter two.
