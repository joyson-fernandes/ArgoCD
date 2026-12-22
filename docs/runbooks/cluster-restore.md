# Cluster restore from the offsite copies

The six Kubernetes node VMs are not in the nightly VM backup. If the cluster is lost, everything below comes back from
S3 alone. Manifests: `manifests/cluster-backups/` (Application `cluster-backups`), alerts: `manifests/monitoring-config/backup-alerts.yaml`.

## What exists

Bucket `s3://joysontech-rmm-db-offsite-061051257340` (eu-west-2, versioning on, Object Lock governance 14 days, every object
expires after 30 days). Every object is a CMS file (`openssl cms -encrypt`, AES-256-CBC) encrypted to the public certificate
in ConfigMap `cluster-backup-cert`. The private key is held by the owner; it is not in the cluster or this repository.
The in-cluster user (`rmm-db-offsite`) can only write; read and list with your own AWS profile.

| Prefix | Source | Job (namespace) | Time (UTC) | Plain content |
|---|---|---|---|---|
| `etcd/etcd-<date>.db.cms` | etcd snapshot, whole cluster state | `etcd-offsite-backup` (`etcd-backup`) | 03:45 | etcd snapshot file |
| `pg/outpost-db/outpost-<date>.dump.cms` | CNPG `outpost/outpost-db`, database `outpost` | `outpost-db-offsite-backup` (`outpost`) | 03:20 | `pg_dump -Fc` |
| `pg/shared-postgres/<db>-<date>.dump.cms` | CNPG `shared-postgres`, databases `app` (empty), `prep`, `umami`, `practiceexams` | `shared-postgres-offsite-backup` (`shared-postgres`) | 03:25 | `pg_dump -Fc` each |
| `pvc/phpipam-db/phpipam-db-<date>.sql.gz.cms` | phpIPAM MariaDB, all databases | `phpipam-db-offsite-backup` (`phpipam`) | 03:35 | gzip SQL (`mariadb-dump --single-transaction`) |
| `pvc/uptime-kuma-data/*.tar.gz.cms` | Uptime Kuma data volume (no logs) | `uptime-kuma-offsite-backup` (`uptime-kuma`) | 03:40 | tar.gz, SQLite copied with the SQLite backup API |
| `pvc/practiceexams-access-data/*.tar.gz.cms` | practiceexams-access data volume | `practiceexams-access-offsite-backup` (`practiceexams-access`) | 03:42 | tar.gz, same |

Older jobs in the same bucket: `rmm/` (RMM databases, CA and secrets key, `rmm-offsite-backup`). The sealed-secrets controller
keys and the RMM secrets are in `key-backup` (nightly 03:30); the rmm and backstage-prod databases are covered by their own jobs.
Not backed up on purpose: Loki, Prometheus, Grafana, Tempo, registry-mirror, the NATS JetStream volumes, and the old `rmm-data` volume
(its CA and secrets key are identical to the Secrets already in `key-backup`; releases come from the database).
Postgres roles are not dumped (no superuser access): CNPG recreates them from the Cluster/Database manifests and the sealed secrets in git.

Each job checks its own plaintext before encrypting and fails if it is empty or invalid (`etcdutl snapshot status`,
`pg_restore --list`, `tar -tzf`, SQLite `integrity_check`, the `-- Dump completed` line for MariaDB).

Status of these steps: the backup side was run and checked (see below); the restore steps below have not been rehearsed end to end,
because the private key is offline. Rehearse once with the key before relying on them.

## Decrypt any object

```
aws s3 cp s3://joysontech-rmm-db-offsite-061051257340/<key> file.cms
openssl cms -decrypt -binary -inform DER -in file.cms -inkey <private key held by the owner> -recip <cluster-backup-cert cert.pem> -out file.plain
```

## etcd (control plane lost or corrupted)

kubeadm stacked etcd, members `prod-k8s-m01` 10.0.2.10, `prod-k8s-m02` 10.0.2.13, `prod-k8s-m03` 10.0.2.15. Get `etcdutl` from the
etcd release matching 3.6.x (or from image `registry.k8s.io/etcd:3.6.8-0`).
1. Decrypt the newest `etcd/` object to `etcd.db`; copy it to all three control-plane nodes.
2. On every control-plane node move the static pod manifests out of `/etc/kubernetes/manifests` (stops etcd and the API server), then `mv /var/lib/etcd /var/lib/etcd.old`.
3. On each node (own `--name` and IP): `etcdutl snapshot restore etcd.db --name prod-k8s-m0X --initial-cluster prod-k8s-m01=https://10.0.2.10:2380,prod-k8s-m02=https://10.0.2.13:2380,prod-k8s-m03=https://10.0.2.15:2380 --initial-cluster-token restore-1 --initial-advertise-peer-urls https://<node ip>:2380 --data-dir /var/lib/etcd`.
4. Put the manifests back on all three nodes; wait for `etcdctl endpoint health --cluster` (certs in `/etc/kubernetes/pki/etcd`).
5. Expect stale state newer than the snapshot to be gone: check `kubectl get nodes`, then let ArgoCD resync. Pods on workers keep their own data.
6. If the whole cluster VMs are gone, rebuild with kubeadm first (Terraform in the k8s-cluster repo), restore etcd on the first control plane only (`--initial-cluster` with just it), and join the others after.
Also keep `/etc/kubernetes/pki` (kubeadm CA): it is not in the snapshot.

## Postgres (outpost-db, shared-postgres)

1. Recreate the CNPG cluster from git first (ArgoCD). For outpost the bootstrap creates the database `outpost` with the extensions `vector`, `citext`, `pgcrypto` (these need superuser, so do not restore them as the app user). For shared-postgres the Database resources create `prep`, `umami`, `practiceexams` with their owners.
2. Decrypt the dump (`<db>-<date>.dump.cms`).
3. Copy it into the primary pod and restore as superuser through the local socket: `kubectl -n outpost cp outpost.dump outpost-db-1:/var/lib/postgresql/data/tmp.dump -c postgres` then `kubectl -n outpost exec outpost-db-1 -c postgres -- pg_restore -d outpost --clean --if-exists --no-owner --role=outpost /var/lib/postgresql/data/tmp.dump` (use the current primary pod: `kubectl -n outpost get cluster outpost-db`).
4. For shared-postgres repeat per database (`-d prep --role=prep`, and so on). `app` is empty and needs no restore.
5. Delete the temporary file, restart the application pods, check a login or page.

## PVC data

All three volumes are local-path (tied to one node). Recreate the PVC from git (ArgoCD), keep the application scaled to 0 while restoring.
- phpIPAM: start `phpipam-db-0` with an empty volume, then `gunzip -c phpipam-db.sql.gz | kubectl -n phpipam exec -i phpipam-db-0 -- sh -c 'mariadb -u root -p"$MYSQL_ROOT_PASSWORD"'`; scale `phpipam-www` and `phpipam-cron` back up.
- Uptime Kuma: scale the deployment to 0; run a one-off pod mounting `uptime-kuma-data` that extracts the archive into `/app/data` (`tar -xzf uptime-kuma-data.tar.gz -C /app/data`); scale back to 1.
- practiceexams-access: same with the volume `practiceexams-access-data` mounted at `/data`.
The SQLite copies are consistent snapshots (SQLite backup API); a monitor result or two from the last minutes before the run can be missing.

## Alerts

`OffsiteBackupStale` (no success in 30 h, or never succeeded) and `OffsiteBackupJobFailed` go to Slack. The same applies to the older
`rmm-offsite-backup`, `backstage-backup` and `key-backup` jobs.
