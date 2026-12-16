# rmm

`main` auto-syncs to production. Before merging anything from the `always-on`
work, run `scripts/check-placeholders.sh`: it fails while any `SEAL-ME-`
SealedSecret placeholder (filled by `scripts/seal-rmm-keys.sh`) or `REPLACE-`
value is left. An encrypted copy also goes offsite (below).

## Offsite backup (S3)

`offsite-backup.yaml` (03:15) uploads to `s3://joysontech-rmm-db-offsite-061051257340/rmm/`, kept 30 days
(`aws/db-backup-bucket.yaml`, stack `rmm-db-offsite-bucket`). The private key is not in the cluster; it is in the
owner's password manager. It opens the certificate authority and the stored-secrets key, so treat it accordingly.

    openssl cms -decrypt -binary -inform DER -inkey key.pem -in X.tar.cms | tar -x   # state.tar and rmm.dump
    pg_restore --no-owner -d rmm rmm.dump

The rows of `agent_release_files` (the installers) are left out: publish the current release again after a restore.
That needs the agent signing key (`rmm-signing/agent-signing-key`), which is NOT in any offsite copy, and neither is
the sealed-secrets key that opens the sealed secrets in this repository.
