# J-03 final hardening package

## Files

Copy the package paths into the repository, replacing the corresponding files.

- `scripts/postgres/grant-runtime-privileges.sql`
- `scripts/postgres/init/10-create-application-roles.sh`
- `scripts/postgres/upgrade-existing-db.sh`
- `scripts/postgres/backup-existing-db.sh`
- `scripts/postgres/backup-secrets.sh` (new)
- `scripts/postgres/README.md`
- `docs/POSTGRESQL_J03_RUNBOOK.md`
- `core/tests/security/test_postgres_runtime_privileges.py`

No `.env`, password, token, database dump, or secret file is included.

## Important policy

1. Migrate as `django_migrator`.
2. Apply the explicit grants as bootstrap administrator:
   `scripts/postgres/apply-runtime-grants.sh`
3. Run security and non-security tests.
4. Repeat the explicit grant script after every future migration.

Default privileges are fail-closed. New objects do not receive runtime access automatically.

## Current secret-source inventory (based on the supplied project archive)

- Project root `.env`: bootstrap DB credential, migrator/runtime DB credentials,
  Django secret key, JWT secrets, and non-secret connection settings.
- `envs/dev/django/.env`: application-side settings and Django/JWT secrets.
- `docker-compose.yml`: injects the root DB credentials into the DB container,
  `django_runtime` credentials into `backend`, and `django_migrator`
  credentials into the migration service.
- No `*_FILE` password/secret references or separate mounted secret-file paths
  were present in the supplied project snapshot.

The encrypted secret backup includes the two environment files. If future
configuration introduces `*_FILE` or Docker secret mounts, add those exact host
source files to the backup allowlist after verifying their paths.

## Commands

```sh
# Reapply runtime policy after migration
scripts/postgres/apply-runtime-grants.sh

# Database + role/global backup
scripts/postgres/backup-existing-db.sh

# Separate encrypted environment-secret backup (GPG passphrase prompt)
scripts/postgres/backup-secrets.sh

# Verify encrypted archive contents; prompts for the GPG passphrase
gpg --decrypt backups/secrets/project-secrets_YYYYMMDDTHHMMSSZ.tar.gz.gpg | tar -tzf -
```

The database globals dump contains password hashes and must be protected like
a credential backup. Keep the GPG passphrase separate from the encrypted file.
A successful dump/list operation is not a restore drill.
