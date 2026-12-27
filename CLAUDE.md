# apps

GitOps source for the cluster: ApplicationSets in `bootstrap/appsets/` deploy every `app.yaml` under
`infrastructure/**` and `services/**`. Stage 4 of packer → terraform → ansible → apps (Ansible installs
ArgoCD with a root app watching `bootstrap/`); the system overview is `../CLAUDE.md`.

## What runs live

- ArgoCD deploys from `main`. `refresh.yaml` (push to `main`) only runs `argocd app get --refresh` for
  the apps a commit touched; it never syncs. A `[skip ci]` direct push also skips the refresh.
- `jellyfin-plugins.yaml` (daily, push to `main`, dispatch) reads Jellyfin's plugins on the runner (`KUBECONFIG_RAW`),
  keeps `services/media/jellyfin/plugins.yaml` current through bot PR `bot/jellyfin-plugins` (`ORG_DISPATCH_TOKEN`),
  and opens the `jellyfin-plugin-update` issue.
- cluster-apps use RollingSync (CRDs → foundation → controllers → services), which turns autosync and
  self-heal off, so drift doesn't heal by itself. base-configs and infra-configs keep autosync.
- Every Application has `prune: true` plus the resources finalizer: deleting or renaming an app dir, or
  changing its `name`, deletes its resources; deleting an ApplicationSet file cascades to all its apps.
  Storage objects survive only through their `Prune=false,Delete=false` sync-option annotations.
- Renovate never merges: every PR, Renovate's included, waits for a person, and each merge is a deploy. There is
  no release-age soak (no `renovate/stability-days` check), so read the release notes before merging. Platform
  bumps (`infrastructure/`, `bootstrap/`, kube-prometheus-stack, loki, alloy, tempo, alertmanager-ntfy, ntfy) restart
  something many apps depend on: merge them when someone can watch the rollout. The per-app `automerge: false`
  rules in `renovate.json` stay as holds.
- `format.yaml` pushes commits to PR branches; pull before pushing.

## Commands

`validate-and-diff.yml` has the full list: copy a step, don't improvise.

```sh
pre-commit run --files <changed files>
YAMLLINT_CONFIG_FILE=.github/yamllint.yaml yamllint .
# kubeconform: copy the "Validate static manifests" step (fetches schemas)
python3 scripts/check-homepage-coverage.py    # PyYAML + helm
python3 scripts/check-homepage-household.py   # PyYAML + helm: ADR 0018 rules for household
python3 scripts/homepage/generate.py [--check|--inventory]   # PyYAML: pages from homepage/catalog.yaml (ADR 0019)
python3 scripts/homepage/rendercheck/render_check.py [--serve]   # Docker + Playwright: both pages on a mock (ADR 0020)
python3 scripts/homepage/make_icons.py        # Playwright: each page's PNG icon, after its favicon.svg changes
python3 scripts/check-admin-gate.py --base origin/main --override-label admin-gate-removal-approved   # PyYAML + helm: ADR 0014 gate
python3 scripts/check-jellyfin-compat.py      # PyYAML + helm + curl; fetches plugin catalogues when Jellyfin's version changes
python3 scripts/check-argocd-notifications.py # PyYAML + helm: ntfy bodies stay valid JSON
python3 scripts/check-alert-policy.py docker run --rm -i --network none --entrypoint promtool prom/prometheus:<ver>
node scripts/check-linuxserver-tags.mjs       # offline assertion on renovate.json
python3 scripts/check-image-digests.py --base origin/main   # PyYAML: a tag moved but its sha:/digest: didn't
python3 scripts/check-image-digests.py --registry           # PyYAML + docker buildx: every pin vs its tag, by hand
python3 scripts/check-readme-images.py
helm template configs infrastructure/configs -f templates/globals.yaml
```

Seal secrets offline with `scripts/seal.sh <name> <namespace> [--cluster-wide]`; never commit plaintext.

## Safe vs ask first

- Safe: everything under Commands, `helm template`, `kubeconform`.
- Ask first: `kubectl`, `argocd`, `helm install/upgrade/uninstall` against the cluster (live ops run from
  VM300, never this workstation), pushing to `main`, merging PRs, `gh workflow run`.

## Before calling a change done

Run yamllint, the CI steps for what you touched, and render changed charts with the real value layers.
Report what ran. The PR's ArgoCD diff preview is the review of record; renders don't qualify storage.

## Gotchas and past decisions

- Service values layer `templates/globals.yaml` → `templates/common.yaml` → extras → base or own
  `values.yaml` → variant `values.yaml` only with `valuesOverride: true` (`bootstrap/appsets/cluster-apps.yaml`).
  `common.yaml` reaches only `services/**`.
- An app's `name` must equal its directory (refresh scoping). Keep the `argocd-diff-preview/watch-pattern`
  annotations, or the diff preview comes back empty.
- Set `storageClass` explicitly (ADR 0009): local-path stays default; app-template ignores `global.storageClass`.
- No `cluster.local` service FQDNs (ndots leak; CI greps for them): use `service` or `service.namespace`.
- `templates/ingress-chart` picks entrypoints and middlewares from `domainType`. Every ingress host goes on
  homepage-admin, non-internal ones on homepage too (`check-homepage-coverage.py`).
- Homepage pages come from homepage/catalog.yaml (ADR 0019, 0020): edit the catalog or `homepage/pages/`, run
  `generate.py` and commit both. Never edit the two ConfigMaps by hand; a new app's tile goes in the catalog.
- `authAdmin` means the ADR 0014 gate (`authentik-internal-gate`); `-ru` variants inherit it. The gate ignores `?app=`.
  Taking a host out of the gate (dropping `authAdmin` or `auth`, going public, deleting the app) fails rule 16 unless
  the PR has the `admin-gate-removal-approved` label; only Ben adds it.
  Never rename `authentik Admins`. After the admin-middleware cleanup, fix forward, don't revert.
- Authentik login CSS and mails follow ADR 0021: glass only through `ak-flow-executor`, class selectors only in the
  `no-hook` block, mails readable with all CSS removed. Brand CSS reaches the admin and user pages too.
- Every Authentik application needs a binding: with `core_default_app_access` off (ADR 0016) an unbound app denies
  everyone. Open apps bind the `Any account` policy in `blueprints/app-access.yaml`.
- New Authentik OIDC apps are blueprints (ADR 0024): run `scripts/new-oidc-app.sh`; it seals the client secret for
  Authentik and the app and writes `blueprints/oidc/<slug>.yaml` with the app's binding. Never print the secret.
- Traefik sends HSTS with includeSubDomains on websecure and websec-int: every name under starktastic.net and
  benplus.app must keep valid TLS, or browsers refuse it for a year.
- Retained storage (`infrastructure/base-configs/files/retained-volumes.json`, `docs/runbooks/storage-vm-*.md`):
  PVs are static and rendered from the inventory; grow a volume with `storage-vm-growth.md`; never force-detach,
  recreate images, drop RWOP or prune protection, or fake markers to pass a guard.
- A new app on a retained volume: run `python3 scripts/new-retained-volume.py <app dir> <retained|regenerable>`.
  It writes `retained:` and the inventory entry, and refuses a live app and a reused id; a hand-typed entry
  skips both refusals. Class never changes afterwards and decides off-site backup. Pin the pod to a worker in
  `values.yaml` (`node-role.kubernetes.io/worker: "true"`); the master cannot attach the volume.
- Maintenance holds are an operation-owned AppProject deny window; toggling autosync is not a hold.
- Renovate never moves a digest kept in a sibling `sha:`/`digest:` key; pin as `tag: <ver>@sha256:…` instead.
  kube-prometheus-stack's Prometheus and Alertmanager must keep `sha:` (the chart copies `tag` into the
  operator's `version:`); a custom manager moves tag and `sha:` together through the `# renovate: ... digest=sha256:...`
  comment above each `sha:`. Keep that comment and `sha:` in step if you edit them by hand.
- Only PostgreSQL and TLS certs are backed up. FlareSolverr image changes need the Falco exception (`docs/operations/operator-notes.md`).
- Record decisions as ADRs (`docs/adr/`). `docs/superpowers/`, `docs/handoffs/`, `BACKLOG.md` are history.

## Contracts

Changing a contract means changing both sides together; see `../CLAUDE.md`.

- ← ansible: root app, ArgoCD settings, org secret `KUBECONFIG_RAW` (used by `refresh.yaml` and `jellyfin-plugins.yaml`). apps owns
  `infrastructure/configs/templates/argocd/` (notifications ConfigMap and Secret).
- ← ansible metrics: `roles/bootstrap_cluster/tasks/argocd.yml` enables the applicationset and
  notifications metrics Services and sets `controller.metrics.application.conditions: ComparisonError`.
  `infrastructure/configs/templates/argocd/servicemonitor-chart-metrics.yaml` scrapes them; the argocd
  group in `services/operations/kube-prometheus-stack/manifests/custom-rules.yaml` alerts on them.
- ↔ ansible: `scripts/sealed-secrets-cert.pem` (ansible seeds the key and pins this file by SHA), worker
  labels, the storage VM inventory (`infrastructure/base-configs/files/retained-volumes.json`) and its alerts
  (`services/operations/kube-prometheus-stack/manifests/storage-vm.yaml`), the pve node-exporter target and
  homelab-backup's textfile metrics (`services/operations/kube-prometheus-stack/manifests/pve.yaml`), the
  `infrastructure/base-configs/templates/cert-backup` layout, NFS in `templates/globals.yaml`.

## Git

Commit only in this repo. Never push or open PRs unless asked. Never commit secrets or unsealed values.
