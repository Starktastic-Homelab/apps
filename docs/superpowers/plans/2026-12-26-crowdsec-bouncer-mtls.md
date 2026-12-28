# CrowdSec Bouncer mTLS Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Traefik's CrowdSec bouncer and the LAPI authenticate each other with certificates, and a cluster rebuild needs no manual step.

**Architecture:** The cert-manager app owns a long-lived CrowdSec CA. The CrowdSec chart and a new Certificate in `traefik-system` are issued from it. The bouncer switches to that certificate in a second PR, after Traefik has it mounted.

**Tech Stack:** cert-manager 1.22.0, CrowdSec chart 0.24.3, Traefik chart 43.3.1, bouncer plugin 1.8.5, ArgoCD

**Spec:** `docs/adr/0027-crowdsec-bouncer-mtls.md`

## Global Constraints

- Three PRs, merged in order. Never put Task 2 in the same PR as Task 1: `infra-configs` syncs on its own and could load the middleware before Traefik has the files, which breaks every host behind the bouncer.
- The bouncer CN is `traefik-bouncer`, never `traefik`. OU is `bouncer-ou`.
- Do not set `client_verification` on LAPI: it breaks the health probes.
- Pushing, opening PRs, merging and every step marked **LIVE** need Ben's OK first. Never print a `tls.key` or the bouncer key.
- After each merge: `~/Projects/homelab/argo-wait-synced.py <app> <merge-sha>` for the apps named in the task.

## Review Focus

- Rebuild with the old PostgreSQL data: `traefik@<ip>` API key rows exist, and the new client must not collide with them (Task 1 step 5 checks the CN; Task 2 step 4 checks the live row).
- CrowdSec certificates still signed by the old CA when the bouncer switches: every public host would return 403 (Task 1 step 8 blocks Task 2).
- Middleware paths that don't match the mount: the middleware doesn't load (Task 2 step 2).
- cert-manager not ready when Traefik first starts: Traefik must wait and then start by itself (Task 3 step 2).
- Renewal: Traefik must restart, because the plugin reads its files once (Task 3 step 2).

---

### Task 1 (PR 1): CA, certificates and mount

**Files:**
- Create: `infrastructure/system/cert-manager/manifests/templates/crowdsec-ca.yaml`
- Create: `infrastructure/controllers/traefik/manifests/templates/crowdsec-bouncer-certificate.yaml`
- Modify: `infrastructure/system/crowdsec/values.yaml` (`tls.certManager`), `infrastructure/controllers/traefik/values.yaml` (`volumes`)
- Already on the branch: `docs/adr/0027-crowdsec-bouncer-mtls.md`, `docs/adr/README.md`, this plan

**Interfaces:**
- Produces: ClusterIssuer `crowdsec-ca`; Secret `traefik-system/crowdsec-bouncer-tls`; files `/etc/crowdsec-tls/{ca.crt,tls.crt,tls.key}` in Traefik

- [ ] **Step 1: Create `crowdsec-ca.yaml`**

```yaml
# CA for CrowdSec's LAPI, agent and bouncer certificates (ADR 0027). It lives here because cert-manager reads a
# ClusterIssuer's Secret from its own namespace, and because this app deploys before Traefik and CrowdSec.
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: crowdsec-ca-selfsigned
  annotations:
    argocd.argoproj.io/sync-wave: "1"
spec:
  selfSigned: {}
---
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: crowdsec-ca
  namespace: cert-manager
  annotations:
    argocd.argoproj.io/sync-wave: "2"
spec:
  isCA: true
  commonName: crowdsec-ca
  secretName: crowdsec-ca
  duration: 87600h # 10 years
  renewBefore: 8760h # 1 year
  privateKey:
    algorithm: ECDSA
    size: 256
    # A new key would break trust with every certificate already issued.
    rotationPolicy: Never
  issuerRef:
    name: crowdsec-ca-selfsigned
    kind: ClusterIssuer
---
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: crowdsec-ca
  annotations:
    argocd.argoproj.io/sync-wave: "3"
spec:
  ca:
    secretName: crowdsec-ca
```

- [ ] **Step 2: Create `crowdsec-bouncer-certificate.yaml`**

```yaml
# Client certificate for the CrowdSec bouncer plugin (ADR 0027).
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: crowdsec-bouncer
  namespace: traefik-system
spec:
  secretName: crowdsec-bouncer-tls
  # Never "traefik": LAPI refuses a certificate client whose name exists as an API key client.
  commonName: traefik-bouncer
  subject:
    organizationalUnits:
      - bouncer-ou
  usages:
    - digital signature
    - client auth
  # Each renewal restarts Traefik (Reloader), so renew rarely.
  duration: 8760h # 1 year
  renewBefore: 720h # 30 days
  privateKey:
    algorithm: ECDSA
    size: 256
  issuerRef:
    name: crowdsec-ca
    kind: ClusterIssuer
```

- [ ] **Step 3: Set the issuer in `infrastructure/system/crowdsec/values.yaml`**, under `tls.certManager`, next to `enabled: true`

```yaml
    # CA from the cert-manager app; the chart's own CA changes its key every 60 days (ADR 0027).
    issuerRef:
      name: crowdsec-ca
      kind: ClusterIssuer
```

- [ ] **Step 4: Add the mount in `infrastructure/controllers/traefik/values.yaml`**, after `crowdsec-bouncer-key` in `volumes`

```yaml
  - name: crowdsec-bouncer-tls
    mountPath: /etc/crowdsec-tls
    type: secret
```

- [ ] **Step 5: Render and check**

```sh
G=templates/globals.yaml; O=$(mktemp -d)
helm template crowdsec crowdsec --repo https://crowdsecurity.github.io/helm-charts --version 0.24.3 -n crowdsec -f $G -f infrastructure/system/crowdsec/values.yaml > $O/cs.yaml
helm template traefik traefik --repo https://traefik.github.io/charts --version 43.3.1 -n traefik-system -f $G -f infrastructure/controllers/traefik/values.yaml > $O/tr.yaml
helm template x infrastructure/system/cert-manager/manifests -f $G > $O/cm.yaml
helm template x infrastructure/controllers/traefik/manifests -f $G > $O/trm.yaml
grep -c 'name: crowdsec-ca$' $O/cs.yaml                       # 3: lapi, agent and bouncer issuerRef
grep -cE 'crowdsec-root-(issuer|secret)|crowdsec-ca-issuer' $O/cs.yaml   # 0
grep -A1 'mountPath: /etc/crowdsec-tls' $O/tr.yaml            # name: crowdsec-bouncer-tls
grep -A1 'commonName' $O/trm.yaml                             # traefik-bouncer
grep -E 'rotationPolicy|duration' $O/cm.yaml                  # Never, 87600h
```

- [ ] **Step 6: Run the repo checks**

Run: `pre-commit run --files <changed files>` and `YAMLLINT_CONFIG_FILE=.github/yamllint.yaml yamllint .`
Expected: both pass. CI runs the rest, including the ArgoCD diff.

- [ ] **Step 7: Commit**, then with Ben's OK push and open PR 1

Message: `feat(crowdsec): issue certificates from a stable CA and give Traefik one`

- [ ] **Step 8: LIVE, after the merge.** Wait for `cert-manager`, `crowdsec` and `traefik`. Expect a Traefik rollout and brief 403s while LAPI restarts. Then:

```sh
kubectl get certificate -A | grep crowdsec      # crowdsec-ca, -lapi, -agent, -bouncer (two namespaces): all True
ca() { kubectl get secret -n "$1" "$2" -o jsonpath='{.data.ca\.crt}' | sha256sum; }
ca cert-manager crowdsec-ca; ca crowdsec crowdsec-lapi-tls; ca crowdsec crowdsec-agent-tls; ca traefik-system crowdsec-bouncer-tls   # four equal hashes
```

Prove the login before anything depends on it (`umask 077`, files on tmpfs, removed at the end):

```sh
umask 077; D=$(mktemp -d /dev/shm/cs-XXXX); trap 'rm -rf "$D"; kill %1' EXIT
for k in ca.crt tls.crt tls.key; do kubectl get secret -n traefik-system crowdsec-bouncer-tls -o go-template="{{index .data \"$k\" | base64decode}}" > "$D/$k"; done
kubectl port-forward -n crowdsec svc/crowdsec-service 18080:8080 >/dev/null & sleep 3
curl -s -o /dev/null -w '%{http_code}\n' --cacert "$D/ca.crt" --cert "$D/tls.crt" --key "$D/tls.key" \
  --connect-to crowdsec-service.crowdsec.svc.cluster.local:8080:127.0.0.1:18080 \
  'https://crowdsec-service.crowdsec.svc.cluster.local:8080/v1/decisions/stream?startup=true'
```

Expected: `200`. The same call without `--cert` and `--key` gives `403`. Do not start Task 2 until both are right.

---

### Task 2 (PR 2): switch the bouncer

**Files:**
- Modify: `infrastructure/configs/templates/crowdsec/middleware-bouncer.yaml`

**Interfaces:**
- Consumes: `/etc/crowdsec-tls/{ca.crt,tls.crt,tls.key}` from Task 1, live and checked

- [ ] **Step 1: Replace `crowdsecLapiKeyFile`, the NOTE comment and `crowdsecLapiTLSInsecureVerify`** with

```yaml
      # mTLS (ADR 0027): the files come from Certificate crowdsec-bouncer in the traefik app.
      crowdsecLapiTLSCertificateAuthorityFile: /etc/crowdsec-tls/ca.crt
      crowdsecLapiTLSCertificateBouncerFile: /etc/crowdsec-tls/tls.crt
      crowdsecLapiTLSCertificateBouncerKeyFile: /etc/crowdsec-tls/tls.key
```

- [ ] **Step 2: Render and check**

Run: `helm template configs infrastructure/configs -f templates/globals.yaml | grep -E 'crowdsecLapi'`
Expected: scheme, host and the three `/etc/crowdsec-tls/` paths; no `KeyFile: /etc/crowdsec/`, no `InsecureVerify`.

- [ ] **Step 3: Commit**, then with Ben's OK push and open PR 2

Message: `feat(crowdsec): the Traefik bouncer logs in with its certificate`

- [ ] **Step 4: LIVE, after the merge.** Wait for `infra-configs`, then restart Traefik (`kubectl rollout restart ds/traefik -n traefik-system`): the plugin's update loop belongs to the first instance it loaded, so a running pod can keep using the old login.

```sh
curl -s -o /dev/null -w '%{http_code}\n' https://audiobooks.benplus.app   # 200 or 302; a host behind the bouncer (auth.starktastic.net is not)
kubectl exec -n crowdsec deploy/crowdsec-lapi -- cscli bouncers list       # one traefik-bouncer@<pod ip> per Traefik pod, auth type tls, last pull under 1 min
kubectl logs -n traefik-system -l app.kubernetes.io/name=traefik --tail=-1 --since=10m | grep -iE 'handleStreamTicker|getTLSConfig|validateParams'   # empty
```

**If public hosts fail:** revert PR 2. The key and its mount are still there.

---

### Task 3 (PR 3): prove recovery, then remove the API key

Start this after PR 2 has run for a week.

**Files:**
- Delete: `infrastructure/controllers/traefik/manifests/templates/crowdsec-bouncer-key.yaml`
- Modify: `infrastructure/controllers/traefik/values.yaml` (volume `crowdsec-bouncer-key`), `infrastructure/system/crowdsec/values.yaml` (env `BOUNCER_KEY_traefik` and its comment)

- [ ] **Step 1: LIVE, ask Ben for a time.** This causes brief 403s on public hosts.
- [ ] **Step 2: LIVE, new CA and new certificates**

```sh
kubectl delete secret -n cert-manager crowdsec-ca
kubectl wait -n cert-manager secret/crowdsec-ca --for=create --timeout=2m   # the Certificate can still show its old Ready
kubectl annotate secret -n crowdsec crowdsec-lapi-tls crowdsec-agent-tls crowdsec-bouncer-tls cert-manager.io/issuer-name=reissue --overwrite
kubectl annotate secret -n traefik-system crowdsec-bouncer-tls cert-manager.io/issuer-name=reissue --overwrite
```

The wrong issuer name makes cert-manager reissue in place, as a renewal does. Don't delete these four Secrets: Reloader ignores a deleted and recreated Secret (`reloadOnCreate` and `reloadOnDelete` are off), so Traefik would keep the old CA and return 403 until someone restarts it. A real rebuild is not affected, because pods start after the Secrets exist.

Expected with no further action: new certificates, Reloader restarts LAPI, agents and Traefik, and the checks of Task 1 step 8 and Task 2 step 4 pass within 10 minutes. If a workload didn't restart, record it, restart it by hand, and stop here: don't remove the key.

- [ ] **Step 3: Remove the key** from the three files above. Keep `bouncer-key` in the sealed `crowdsec-secrets`: resealing gains nothing.
- [ ] **Step 4: Check**

Run: `git grep -nE 'crowdsec-bouncer-key|BOUNCER_KEY_traefik' -- ':!docs'`
Expected: no output. Repeat Task 1 steps 5 and 6.

- [ ] **Step 5: Commit**, then with Ben's OK push and open PR 3

Message: `chore(crowdsec): remove the Traefik bouncer API key`

- [ ] **Step 6: LIVE, after the merge.** The key still works until its rows are deleted. In the LAPI pod run `cscli bouncers delete traefik` (it also deletes the `traefik@<ip>` rows), then separately `cscli bouncers delete traefik-bouncer@127.0.0.1` (the test row). Delete the leftover Secret `crowdsec/crowdsec-root-secret`. Repeat the Task 2 step 4 checks.

- [ ] **Step 7: At the next real rebuild**, check the same three commands of Task 2 step 4. Only this proves the full start order.
