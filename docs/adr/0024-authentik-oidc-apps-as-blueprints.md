# ADR 0024: Authentik OIDC apps as blueprints

- **Status:** Proposed
- **Date:** 2026-12-17

## Context

Every Authentik OAuth2/OIDC provider and application so far was made by hand in the admin UI (23 on 2026-12-17), and
only their access bindings are in git (ADR 0016). A Claude session on homelab-ws should be able to add an OIDC app on
its own, through a PR and Argo, with no Authentik admin login on that machine. The repos are public, so a client secret
can't sit in a blueprint.

## Decision

- Each new OIDC app is one blueprint file, `infrastructure/controllers/authentik/manifests/blueprints/oidc/<slug>.yaml`,
  in the `authentik-oidc-blueprints` ConfigMap. It holds the provider, the application and the app's access binding.
  The binding lives in the same file because `app-access.yaml` is atomic: a binding there to an application not yet
  created would fail all of app-access.
- The client secret is key `<slug>` of the SealedSecret `authentik-oidc-clients` (namespace authentik), mounted on the
  worker at `/oidc-clients`; the blueprint reads it with `!File /oidc-clients/<slug>`. The app gets the same value in
  its own SealedSecret.
- `scripts/new-oidc-app.sh` makes the secret, seals it into both (offline, with `scripts/sealed-secrets-cert.pem`),
  never prints it, writes the blueprint from `blueprints/oidc/TEMPLATE.yaml.tmpl` and lists it in the kustomization.
  The template copies the settings every existing provider shares: implicit-consent authorization, default
  invalidation flow, the self-signed signing key, `openid email profile`, hashed user ID, per-provider issuer, strict
  redirect URIs, 1 min / 5 min / 30 days token validity. Access defaults to `authentik Admins`.
- For what blueprints can't do, the service account `oidc-app-manager` (blueprint `oidc-app-manager.yaml`) may view
  and add applications and OAuth2 providers. Ben makes its API token by hand; it lives on homelab-ws only.

## Rationale

- `!File` over `!Env`: a file needs one volume for all apps, while an env var needs a chart values edit per app and a
  pod restart to change.
- If the secret file is missing, `!File` gives null, the provider fails validation ("may not be null") and the whole
  import changes nothing, so a provider never goes live with an empty or generated secret. Authentik retries failed
  blueprints at its hourly discovery, so a secret that arrives after the ConfigMap is picked up within the hour.
- The service account gets no change or delete permission: Authentik shows a provider's client secret to anyone who
  may change it, so change rights would expose every app's secret, Argo CD's and Vaultwarden's included. An application
  it adds has no binding and so denies everyone (ADR 0016) until a blueprint binds it.
- Existing UI-made apps are not adopted here. Adopting one means matching its live identifiers exactly, or the import
  makes a duplicate or fails on `client_id`; each is its own reviewed change.

## Consequences

- Authentik re-imports a blueprint only when its file changes. Rotating a secret means resealing both copies and
  changing the blueprint (its `Secret sealed:` date line).
- Role permissions in a blueprint are only ever added. Removing one from `oidc-app-manager.yaml` does not revoke it;
  remove it in the UI as well.
- Deleting an app: set every entry in its file to `state: absent`, let it apply, then delete the file, its
  kustomization line and its `authentik-oidc-clients` key.
- Adding a key to `authentik-oidc-clients` changes the mounted Secret, and Reloader restarts the worker.
- Adopting a UI-made app: its file copies the live provider and application but leaves out `client_id` and
  `client_secret` (an existing object is updated partially, so both keep their values, and random client IDs stay out
  of git). Every entry carries `conditions` that `!Find` the object it matches and everything it refers to, so a
  missing or renamed object fails the import instead of creating a provider or unsetting a field. Its binding stays
  in `app-access.yaml`. Before each adoption PR, a rolled-back probe applies the file and shows that nothing changes.
  ByteStash is the pilot.
