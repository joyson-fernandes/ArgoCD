#!/usr/bin/env bash
# Checks the RMM instance template (instances/rmm) against production's settings. Run it after any change to
# manifests/rmm, apps/nats-rmm.yaml, apps/traefik.yaml or instances/rmm; it fails when:
#   - the template does not render (one copy or three, with a test host name set the way the install sets it);
#   - anything of production's reaches an instance: its host names, cloud account, tenant, buckets, regions, LAN
#     addresses, VMware hosts, sealed or plain Secrets, Prometheus or Cilium objects;
#   - the server gets a setting that is not on the list below (a new production setting must be looked at first:
#     add it here, or take it out in instances/rmm/patches/rmm-server.yaml);
#   - a route or certificate answers to any name but the instance's own;
#   - the messaging values or a chart version differ from production's beyond the documented differences;
#   - an instance Application file that links to production's points outside this repository.
# Needs kubectl (with kustomize), yq (mikefarah v4) and jq. Changes nothing.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
INST="$ROOT/instances/rmm"
FAILS=0
fail() { echo "FAIL: $*" >&2; FAILS=$((FAILS + 1)); }
for t in kubectl yq jq; do command -v "$t" >/dev/null || { echo "check-rmm-instance: $t is not installed" >&2; exit 2; }; done
TMP="$(mktemp -d)"
trap 'rm -r "$TMP"' EXIT

HOST=rmm-check.example.org
AGENTS=rmm-check-agents.example.org
# Production markers: none of these may appear in anything an instance installs.
DENY='joysontech|061051257340|aa914f3a|eu-west-2|amazonaws|10\.0\.1\.|10\.0\.3\.|esxi|vcenter|joy-vc|minio|rmm-backups|tofu-state|alerts@'
# The server's settings in an instance (names only).
ENV_ALLOWED='RMM_CLUSTER RMM_COPY_ID RMM_CA_DIR RMM_SECRETS_KEY_FILE RMM_NATS_URL RMM_NATS_CA_FILE RMM_NATS_CREDS
RMM_NATS_CALLOUT_SEED RMM_NATS_PUBLIC_URL RMM_NATS_REPLICAS RMM_RELEASES_FROM_DB RMM_DATA_DIR DB_USER DB_PASSWORD
RMM_DATABASE_URL RMM_DATABASE_DIRECT_URL RMM_HTTP_ADDR RMM_PUBLIC_URL RMM_ALLOWED_ORIGINS RMM_TRUSTED_PROXIES
RMM_ENABLE_SHELL RMM_GUACD_ADDR RMM_IAC_RUNNER_URL RMM_AGENT_RUNNER_URL RMM_AGENT_RUNNER_TOKEN RMM_AGENT_API_ADDR
RMM_AGENT_API_URL RMM_STUB_TENANT_NAME RMM_STUB_EMAIL RMM_STUB_PASSWORD'

# --- render, as the install Job asks Argo CD to: a copy of the files it reads, with the component and the names -----
for n in 1 3; do
  w="$TMP/c$n"
  mkdir -p "$w/manifests" "$w/instances"
  cp -R "$ROOT/manifests/rmm" "$w/manifests/rmm"
  cp -R "$INST" "$w/instances/rmm"
  H="$HOST" A="$AGENTS" N="$n" yq -i '
    .components = ["components/copies-" + strenv(N)] |
    .patches += [{"target": {"kind": "ConfigMap", "name": "rmm-instance"},
                  "patch": ([{"op": "replace", "path": "/data/host", "value": strenv(H)},
                             {"op": "replace", "path": "/data/agents_host", "value": strenv(A)}] | to_json)}]' \
    "$w/instances/rmm/kustomization.yaml"
  if ! kubectl kustomize --load-restrictor LoadRestrictionsNone "$w/instances/rmm" >"$TMP/render-$n.yaml" 2>"$TMP/err"; then
    fail "the template does not render with copies-$n: $(cat "$TMP/err")"
    continue
  fi
  r="$TMP/render-$n.yaml"
  # Leaks.
  if grep -nE '^ *env: production$' "$r" >"$TMP/envs"; then fail "copies-$n: objects labelled as production:"; sed 's/^/    /' "$TMP/envs" >&2; fi
  if grep -niE "$DENY" "$r" >"$TMP/leaks"; then fail "copies-$n: production's settings reach an instance:"; sed 's/^/    /' "$TMP/leaks" >&2; fi
  bad_kinds="$(yq -N '.kind' "$r" | grep -xE 'Namespace|Secret|SealedSecret|CiliumNetworkPolicy|CiliumClusterwideNetworkPolicy|PodMonitor|ServiceMonitor|PrometheusRule|CronJob|PersistentVolumeClaim' | sort -u | tr '\n' ' ' || true)"
  [ -z "$bad_kinds" ] || fail "copies-$n: kinds an instance must not have: $bad_kinds"
  [ "$(yq -N 'select(.kind == "ConfigMap" and .metadata.name == "rmm-instance") | .metadata.name' "$r")" = "" ] || fail "copies-$n: the settings ConfigMap must not be deployed"
  # The server's settings.
  for e in $(yq -N 'select(.kind == "Deployment" and .metadata.name == "rmm-server") | .spec.template.spec.containers[] | select(.name == "rmm-server") | .env[].name' "$r"); do
    case " $(tr '\n' ' ' <<<"$ENV_ALLOWED") " in *" $e "*) ;; *) fail "copies-$n: rmm-server setting $e is not on the instance's list" ;; esac
  done
  # Names: every route and certificate answers to the instance's names only.
  # shellcheck disable=SC2016 # the backticks are Traefik's rule syntax
  names="$( { grep -oE 'Host(SNI)?\(`[^`]*`\)' "$r" | sed -E 's/.*\(`([^`]*)`\)/\1/'
               yq -N 'select(.kind == "Certificate") | (.spec.dnsNames[], .spec.commonName) | select(. != null)' "$r" | grep -vE '\.svc(\.cluster\.local)?$' | grep -vxE 'rmm-nats|rmm-nats\.rmm' || true
               yq -N 'select(.kind == "Deployment" and .metadata.name == "rmm-server") | .spec.template.spec.containers[0].env[] | select(.name == "RMM_PUBLIC_URL" or .name == "RMM_ALLOWED_ORIGINS" or .name == "RMM_NATS_PUBLIC_URL" or .name == "RMM_STUB_EMAIL") | .value' "$r" | sed -E 's#^[a-z]+://##; s#^[^@]*@##'
             } | sort -u)"
  for h in $names; do
    [ "$h" = "$HOST" ] || [ "$h" = "$AGENTS" ] || fail "copies-$n: a name that is not the instance's: $h"
  done
  echo "$names" | grep -qx "$HOST" || fail "copies-$n: the console name did not reach the routes"
  echo "$names" | grep -qx "$AGENTS" || fail "copies-$n: the agents' name did not reach the routes"
  # Copies.
  want=$([ "$n" = 1 ] && echo 1 || echo 3)
  got="$(yq -N 'select(.kind == "Deployment" and .metadata.name == "rmm-server") | .spec.replicas' "$r")"
  [ "$got" = "$want" ] || fail "copies-$n: rmm-server has $got copies"
  got="$(yq -N 'select(.kind == "Cluster" and .metadata.name == "rmm-db") | .spec.instances' "$r")"
  [ "$got" = "$want" ] || fail "copies-$n: rmm-db has $got instances"
  got="$(yq -N 'select(.kind == "Deployment" and .metadata.name == "rmm-server") | .spec.template.spec.containers[0].env[] | select(.name == "RMM_NATS_REPLICAS") | .value' "$r")"
  [ "$got" = "$want" ] || fail "copies-$n: RMM_NATS_REPLICAS is $got"
  # The migrations wait for the database on a new cluster.
  [ "$(yq -N 'select(.kind == "Job" and .metadata.name == "rmm-migrate") | .metadata.annotations["argocd.argoproj.io/hook"]' "$r")" = Sync ] ||
    fail "copies-$n: rmm-migrate must be a Sync hook (a PreSync hook runs before the database exists)"
done

# --- messaging values and chart versions stay in step with production ------------------------------------------------
yq '.spec.source.helm.values' "$ROOT/apps/nats-rmm.yaml" | yq -o=json '... comments="" | .promExporter.podMonitor = {"enabled": false} | .global.labels.env = "instance"' | jq -S . >"$TMP/prod-nats.json"
# shellcheck disable=SC2016 # yq's own variables
yq eval-all -o=json '. as $i ireduce ({}; . * $i)' "$INST/nats/values.yaml" "$INST/nats/copies-3.yaml" | jq -S . >"$TMP/inst-nats.json"
diff -u "$TMP/prod-nats.json" "$TMP/inst-nats.json" >"$TMP/nats.diff" || { fail "instances/rmm/nats differs from production's apps/nats-rmm.yaml values:"; sed 's/^/    /' "$TMP/nats.diff" >&2; }
[ "$(yq '.config.cluster.enabled' "$INST/nats/copies-1.yaml")" = false ] || fail "nats/copies-1.yaml must turn the messaging cluster off"
if grep -niE "$DENY" "$INST/nats/"*.yaml >"$TMP/leaks"; then fail "production's settings in instances/rmm/nats:"; sed 's/^/    /' "$TMP/leaks" >&2; fi
chart() { yq -N '([.spec.source] + (.spec.sources // []))[] | select(. != null and .chart != null) | .chart + " " + .targetRevision' "$1"; }
for a in nats-rmm traefik; do
  [ "$(chart "$INST/apps/$a.yaml")" = "$(chart "$ROOT/apps/$a.yaml")" ] || fail "apps/$a.yaml: chart $(chart "$INST/apps/$a.yaml") differs from production's $(chart "$ROOT/apps/$a.yaml")"
done
# The instance's Applications: links stay inside the repository; nothing of production's in them.
for f in "$INST"/apps/*.yaml; do
  if [ -L "$f" ]; then
    t="$(cd "$(dirname "$f")" && cd "$(dirname "$(readlink "$f")")" 2>/dev/null && pwd)" || t=""
    case "$t/" in "$ROOT"/apps/) ;; *) fail "$(basename "$f") links outside apps/ of this repository" ;; esac
  fi
  if grep -niE "$DENY" "$f" >"$TMP/leaks"; then fail "production's settings in instances/rmm/apps/$(basename "$f"):"; sed 's/^/    /' "$TMP/leaks" >&2; fi
  [ "$(yq '.metadata.namespace' "$f")" = argocd ] || fail "$(basename "$f") is not an Argo CD Application in argocd"
done
for a in rmm nats-rmm traefik sealed-secrets cert-manager cnpg-operator; do [ -r "$INST/apps/$a.yaml" ] || fail "instances/rmm/apps/$a.yaml is missing"; done

if [ "$FAILS" -eq 0 ]; then echo "ok: the RMM instance template matches production and holds nothing of it"; else echo "$FAILS problem(s)" >&2; exit 1; fi
