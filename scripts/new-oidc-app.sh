#!/usr/bin/env bash
set -euo pipefail

# Add an Authentik OIDC application as a blueprint (ADR 0024).
# Usage: ./scripts/new-oidc-app.sh <slug> <display name> <redirect URI> <app namespace> <app secret name> \
#          <app secret key> <app sealed-secret file>
# Example: ./scripts/new-oidc-app.sh mealie Mealie https://mealie.starktastic.net/login media mealie-oidc \
#          OIDC_CLIENT_SECRET services/media/mealie/manifests/oidc-sealedsecret.yaml
#
# It makes a random client secret and, without printing or saving it, seals it twice: as key <slug> of
# authentik-oidc-clients (read by the blueprint) and as <app secret key> of the app's Secret (merged into the
# file if it exists, else a new file). Then it writes blueprints/oidc/<slug>.yaml and lists it in the
# kustomization. Needs kubectl and kubeseal; no cluster access (it seals offline with scripts/sealed-secrets-cert.pem).

if [[ $# -ne 7 ]]; then
  sed -n '4,6p' "$0"
  exit 1
fi
SLUG=$1 NAME=$2 REDIRECT=$3 APP_NS=$4 APP_SECRET=$5 APP_KEY=$6 APP_FILE=$7

[[ $SLUG =~ ^[a-z0-9][a-z0-9-]*$ ]] || {
  echo "slug must be lowercase letters, digits and dashes" >&2; exit 1
}
[[ $REDIRECT =~ ^https:// ]] || {
  echo "redirect URI must start with https://" >&2; exit 1
}

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CERT="$REPO/scripts/sealed-secrets-cert.pem"
AK="$REPO/infrastructure/controllers/authentik/manifests"
CLIENTS="$AK/oidc-clients-sealedsecret.yaml"
BLUEPRINT="$AK/blueprints/oidc/$SLUG.yaml"
MARKER="# new-oidc-app.sh: new apps go above this line"

[[ -e $BLUEPRINT ]] && {
  echo "$BLUEPRINT already exists" >&2; exit 1
}
grep -q "^    $SLUG:" "$CLIENTS" && {
  echo "authentik-oidc-clients already has key $SLUG" >&2; exit 1
}
if [[ -e $APP_FILE ]]; then
  if ! grep -q "^  name: $APP_SECRET$" "$APP_FILE" || ! grep -q "^  namespace: $APP_NS$" "$APP_FILE"; then
    echo "$APP_FILE is not SealedSecret $APP_NS/$APP_SECRET" >&2
    exit 1
  fi
  grep -q "^    $APP_KEY:" "$APP_FILE" && {
    echo "$APP_FILE already has key $APP_KEY" >&2; exit 1
  }
fi

SECRET=$(openssl rand -hex 32)
seal() { # <namespace> <secret name> <key> <file>: seal $SECRET as one key, merging when the file exists
  local args=(--cert "$CERT" --format yaml) # without --format, --merge-into rewrites the file as JSON
  [[ -e $4 ]] && args+=(--merge-into "$4")
  kubectl create secret generic "$2" -n "$1" --from-file="$3"=<(printf '%s' "$SECRET") --dry-run=client -o yaml |
    if [[ -e $4 ]]; then kubeseal "${args[@]}"; else kubeseal "${args[@]}" >"$4"; fi
}
seal authentik authentik-oidc-clients "$SLUG" "$CLIENTS"
seal "$APP_NS" "$APP_SECRET" "$APP_KEY" "$APP_FILE"
unset SECRET

python3 - "$AK/blueprints/oidc/TEMPLATE.yaml.tmpl" "$BLUEPRINT" "$SLUG" "$NAME" "$REDIRECT" "$(date -u +%F)" <<'EOF'
import json, sys
src, dst, slug, name, redirect, date = sys.argv[1:]
out = open(src).read()
# JSON strings are valid YAML scalars, so a name with a colon or quote stays one string
for key, value in (("__SLUG__", slug), ("__NAME__", json.dumps(name)), ("__REDIRECT_URI__", json.dumps(redirect)), ("__DATE__", date)):
    out = out.replace(key, value)
open(dst, "w").write(out)
EOF
sed -i "s|^\( *\)$MARKER|\1- $SLUG.yaml=blueprints/oidc/$SLUG.yaml\n&|" "$AK/kustomization.yaml"

cat <<EOF
Done: $BLUEPRINT, key $SLUG in authentik-oidc-clients, key $APP_KEY in $APP_FILE.
Point the app at:
  issuer        https://auth.starktastic.net/application/o/$SLUG/
  client ID     $SLUG
  client secret key $APP_KEY of Secret $APP_NS/$APP_SECRET
Access is authentik Admins only; edit the binding in $BLUEPRINT for an app meant for every account.
EOF
