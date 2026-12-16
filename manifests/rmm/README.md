# rmm

`main` auto-syncs to production. Before merging anything from the `always-on`
work, run `scripts/check-placeholders.sh`: it fails while any `SEAL-ME-`
SealedSecret placeholder (filled by `scripts/seal-rmm-keys.sh`) or `REPLACE-`
value is left. An encrypted copy also goes offsite (below).

## Offsite backup (S3)

`offsite-backup.yaml` (03:15) uploads to `s3://joysontech-rmm-db-offsite-061051257340/rmm/`, kept 30 days
(`aws/db-backup-bucket.yaml`, stack `rmm-db-offsite-bucket`). Each file holds `rmm` (installers included),
`rmm_agents`, the certificate authority and the stored-secrets key. `manifests/key-backup` (03:30) adds the
sealed-secrets keys and all `rmm`/`rmm-signing` secrets, the agent signing key among them.

The private key is not in the cluster: the owner's password manager, and a passphrase-locked copy in
`s3://joysontech-recovery-key-061051257340/`. Full steps: `docs/restore-from-nothing.md` in the rmm repository.
