# RMM instance template

A second, separate RMM installation on another Kubernetes cluster, installed by RMM's pipeline "RMM on a Kubernetes
cluster" (RMM repository: `scripts/dr/bootstrap-cluster.sh --in-cluster --mode fresh`, spec section 16.5).

Nothing in this folder is synced by this repository's own Argo CD: `apps/root.yaml` syncs only `apps/` (not
recursively), and no Application's path is under `instances/`. Production (`apps/rmm.yaml`, `manifests/rmm`) is
used here as it is and never changed by this folder.

## How it is used

The install Job runs in the target cluster at one pinned commit of this repository. It:

1. installs Argo CD (the version RMM carries) and sets `kustomize.buildOptions: --load-restrictor LoadRestrictionsNone`
   in that cluster's `argocd-cm`: `kustomization.yaml` takes its resources from `../../manifests/rmm/*.yaml`, which
   has no kustomization of its own;
2. applies `apps/sealed-secrets.yaml`, `cert-manager.yaml`, `cnpg-operator.yaml` (links to production's own) and
   `apps/traefik.yaml`, pinned to the commit;
3. makes every Secret the instance needs inside the target cluster (they never leave it): the certificate authority
   `rmm-ca`, `rmm-secrets-key`, the messaging keys `rmm-nats-keys` and `rmm-nats-auth`, the first administrator's
   password `rmm-stub-auth`, and the AI agent runner's `rmm-agent-runner-token`, `-checkpoint-key` and `-db`. It
   copies the cluster's download login for the install image (`rmm-bootstrap/rmm-deploy-pull`), when there is one,
   to `rmm/ghcr-pull-secret`;
4. applies `apps/nats-rmm.yaml` and `apps/rmm.yaml`, pinned to the commit, with `copies-1` or `copies-3` chosen and
   the host names set (an Argo CD patch on the ConfigMap `rmm-instance` in `instance.yaml`).

The console answers on the host name given to the pipeline (`rmm.example.com`); agents connect to the same name with
`-agents` added to its first label (`rmm-agents.example.com`). DNS is not changed by the install.

Before it changes anything, the install checks:
- the commit is on this repository's `main` (within its last 500 commits);
- the cluster has none of Argo CD, cert-manager, CloudNativePG, Sealed Secrets or Traefik already (k3s installs
  Traefik by default: start k3s with `--disable traefik`);
- the template, rendered as Argo CD will, holds only the objects, settings and names of a second installation. It
  does the same checks as the preview and refuses a commit that would be blocked.

**Removing an instance.** The clean-up deletes the Applications. The database's volumes belong to its
CloudNativePG `Cluster` (owner references), so they go with it even when the namespace and other volumes are kept.
Copy anything you need out of the database first.

## What an instance has

The console and API (one or three copies), PostgreSQL (CloudNativePG, one instance or three), PgBouncer, NATS with
JetStream (one server or three), remote shell and RDP (guacd), the IaC runner (Ansible playbooks), AI agents (the
runner and its checkpoint database), network policies as in production, and its own certificate authority.

## Not included (each is off until set up for the instance itself)

- **Outgoing mail.** Production's mail account is not used. To add one: seal `RMM_SMTP_USER` and
  `RMM_SMTP_PASSWORD` for the instance's own Sealed Secrets controller and add the `RMM_SMTP_*` settings in an
  overlay of the instance.
- **Backups.** Production's nightly backup (`rmm-backup`) goes to production's storage and is removed. An instance
  has no backup until it is given its own storage.
- **A publicly trusted console certificate.** The console's certificate (`rmm-console`) comes from the instance's
  own certificate authority, which browsers and agents do not trust on their own. Agents enroll over the console's
  address with the system's trusted authorities, so **agents cannot enroll** until the console has a publicly
  trusted certificate (for example a cert-manager ACME issuer for the instance's own domain).
- **Cloud tab and Data sources** (need the platform's own cloud sign-in), **Infra as Code pipelines** (no runners,
  state bucket or tenant), **agent release signing** (`apps/rmm-signing.yaml` holds production's key), production's
  ClusterIssuers (`apps/cert-manager-config.yaml`: production's DNS token) and the Traefik dashboard route.
- **Monitoring objects** (PodMonitor): a new cluster has no Prometheus Operator.

## Keeping it in step with production

- Image tags: nothing to do. The rmm template reads `manifests/rmm/rmm.yaml`, which production's deploys update.
- Chart versions: `apps/sealed-secrets.yaml`, `cert-manager.yaml` and `cnpg-operator.yaml` are links to production's;
  `apps/nats-rmm.yaml` and `apps/traefik.yaml` must name production's chart versions.
- NATS values: `nats/values.yaml` + `nats/copies-3.yaml` must equal production's values apart from the documented
  differences.
- New settings or objects in `manifests/rmm`: they reach an instance unless taken out in `patches/`.

`scripts/check-rmm-instance.sh` checks all of this, and that nothing of production's (host names, cloud account,
tenant, buckets, LAN addresses, VMware hosts, Secrets) reaches an instance. Run it after changing `manifests/rmm`,
`apps/nats-rmm.yaml`, `apps/traefik.yaml` or this folder. RMM's install refuses a commit whose template renders a
Secret, a name other than the instance's or a server setting it does not know.

## Differences from production, and why

- `rmm-migrate` is a Sync hook in wave -1 after the database (wave -2), not a PreSync hook: on a new cluster a
  PreSync hook would run before the database exists.
- The namespace `rmm` is not in the template: the install creates it and labels it with its run, so a later attempt
  and the clean-up know it, and deleting the Application never deletes the namespace.
- Internal-only routes allow every private range (RFC 1918), not only production's network.
- `RMM_TRUSTED_PROXIES` stays production's pod range (`10.244.0.0/16`); on a cluster with another pod range, client
  addresses in the audit log are Traefik's until it is changed.
