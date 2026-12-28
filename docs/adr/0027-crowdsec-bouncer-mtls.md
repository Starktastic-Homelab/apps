# ADR 0027: The Traefik bouncer logs in to CrowdSec with a client certificate

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

The Traefik bouncer plugin reached the CrowdSec LAPI over HTTPS with an API key and without checking the
LAPI's certificate. We want both sides to prove who they are with certificates (mTLS), and this must survive a
full cluster rebuild without manual steps.

Constraints found in the pinned versions (chart 0.24.3, CrowdSec 1.8.3, plugin 1.8.5, cert-manager 1.22.0):

- The chart issues a bouncer certificate, but into `crowdsec`. A pod can only mount Secrets of its own namespace.
- The chart's own CA sets no lifetime and no key policy, so cert-manager's defaults apply: 90 days, and a new key at
  every renewal. Certificates signed before and after a renewal then trust different CAs.
- The plugin fails closed (`updateMaxFailure` 0): when it can't pull from the LAPI, every host behind it returns 403.
  When a certificate file is missing, the middleware doesn't load at all.
- The plugin reads its certificate files once, when it loads.
- LAPI names a certificate client `<CN>@<ip>` and refuses it when that name already exists as an API key client. The
  API key bouncer is registered as `traefik`, and those rows are in PostgreSQL, which survives a rebuild.

## Decision

- The cert-manager app owns a CA for CrowdSec: self-signed ClusterIssuer `crowdsec-ca-selfsigned`, Certificate
  `crowdsec-ca` in `cert-manager` (10 years, `rotationPolicy: Never`), and ClusterIssuer `crowdsec-ca`.
- The CrowdSec chart uses it through `tls.certManager.issuerRef`, and stops rendering its own CA.
- The Traefik app has its own Certificate `crowdsec-bouncer` in `traefik-system`: CN `traefik-bouncer` (never
  `traefik`), OU `bouncer-ou`, one year. Traefik mounts it at `/etc/crowdsec-tls`.
- The bouncer middleware uses that certificate and verifies the LAPI's.
- LAPI keeps client certificates optional: the kubelet's health probes have none.

## Rationale

- **Reflector**, which the chart supports, copies the Secret between namespaces. It is one more component that must
  run before Traefik during a rebuild, and it keeps the 90-day CA.
- **A long-lived certificate sealed in git** needs no issuer, but a person has to renew it.
- **Verifying the LAPI and keeping the API key** still needs a stable CA in `traefik-system`, so it saves little.

## Consequences

- Rebuild: cert-manager is in the `foundation` phase, before Traefik and CrowdSec (`controllers`). It makes a new CA
  and issues every certificate from it. Nothing is restored: `cert-backup` skips every issuer except
  `letsencrypt-prod`. Traefik's pods stay in `ContainerCreating` until their certificate exists.
- Traefik now needs cert-manager for its first start in a new cluster. Later restarts use the stored Secret.
- As before, public hosts return 403 while LAPI is down, including early in a rebuild.
- Reloader restarts Traefik when the certificate renews, about once a year (`maxSurge: 1`, so a new pod starts first).
  If Reloader misses that change, nothing alerts, and public hosts return 403 once the old certificate expires 30 days
  later. Any Traefik restart in between fixes it.
- `CertManagerCertNotReady` and `CertManagerCertExpiringSoon` already cover the new certificates.
- Anything allowed to create a Certificate, in any namespace, can get one from this CA.
- Changing the CA means reissuing the LAPI, agent and bouncer certificates together.
