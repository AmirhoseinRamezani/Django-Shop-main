# PostgreSQL J-03 operations

The full operational procedure, privilege boundary, recovery and known limitations are documented in `docs/POSTGRESQL_J03_RUNBOOK.md`.

## Roles

- Bootstrap: `PG_BOOTSTRAP_USER` (usually the existing `postgres` superuser); never injected into Django.
- `django_migrator`: owns application objects and runs schema migrations.
- `django_runtime`: DML-only identity used by the long-running backend.

The PostgreSQL init scripts execute only when `./postgres/data` is empty. They do not modify an existing cluster.

## Fresh database

```sh
cp .env.example .env
# Replace every placeholder with independent secrets.
docker compose up -d db
docker compose --profile migration run --rm migrate
scripts/postgres/apply-runtime-grants.sh
docker compose up -d backend
```

## Existing database (never deletes or recreates the data directory)

1. Stop application writes: `docker compose stop backend`.
2. Update `.env` with the current bootstrap credential and distinct migrator/runtime credentials.
3. Recreate only the DB container to inject the updated environment: `docker compose up -d --force-recreate db`. The bind-mounted `./postgres/data` is preserved.
4. Capture the old owners and create/validate a custom-format backup:

   ```sh
   scripts/postgres/capture-ownership.sh
   scripts/postgres/backup-existing-db.sh ./backups/django_shop_pre_j03.dump.gpg
   ```

   Perform a restore drill into a separate disposable PostgreSQL instance. `pg_restore --list` alone is not a restore drill.
5. Review the inventory: `scripts/postgres/preflight.sql`. The transfer script is limited to reviewed, non-extension objects in `public`; stop if that schema contains unknown or other-application objects.
6. Run the two-phase upgrade only after the backup/restore drill and inventory review:

   ```sh
   J03_BACKUP_VERIFIED=YES J03_CONFIRM_PUBLIC_SCHEMA_OWNERSHIP=YES scripts/postgres/upgrade-existing-db.sh
   ```

7. Verify with `scripts/postgres/verify-roles.sql`. Run migrations and cut over the backend:

   ```sh
   docker compose --profile migration run --rm migrate
   docker compose up -d backend
   ```

The upgrade script changes only role attributes/passwords, reviewed ownership and grants. It does not drop databases, tables, sequences, roles or volumes. The script revokes all role memberships involving the dedicated runtime/migrator roles; review the preflight membership inventory before confirmation.

## Test databases

Runtime has no `CREATEDB`. Prepare two separate databases:

```sh
scripts/postgres/prepare-test-db.sh
scripts/postgres/prepare-security-db.sh
docker compose exec backend pytest -q
```

`pytest.ini` enables `--reuse-db`. The `test_<PGDB_NAME>` database grants `TRUNCATE` to runtime solely for Django transactional test cleanup. The `security_<PGDB_NAME>` database uses the production runtime grants with no TRUNCATE; direct DDL/privilege-denial tests connect there using the real `django_runtime` credential. Neither database is the application data database, and neither provisioning script drops or recreates a database.

## Important limitations

- `public` is the only application schema currently configured. Additional schemas or unreviewed objects require a separately reviewed ownership allowlist before transfer.
- The upgrade revokes `CREATE` and `TEMPORARY` from `PUBLIC` at database scope. Review other database users first and explicitly grant required privileges to any legitimate non-application principal.
- Runtime CRUD is granted to ordinary business tables; the Order/Payment/PaymentAttempt/Refund/PaymentResolution tables allow SELECT/INSERT/UPDATE but not DELETE, and GatewayLog is SELECT/INSERT only. Framework metadata is narrower (`django_migrations`, `django_content_type`, `auth_permission` and `django_site` are read-only; `django_admin_log` is append-only; `django_session` is CRUD). New framework tables need explicit review.
- `django_runtime` has table-level UPDATE and therefore can issue direct SQL updates to any column in business tables. J-02 repository/ORM protections remain application-level; J-03 does not establish database-level lifecycle authorization.
- Ownership rollback SQL is captured in ignored `scripts/postgres/state/rollback_ownership.sql`. Review and execute it only with `J03_CONFIRM_OWNERSHIP_ROLLBACK=YES`; it restores owners, not grants or data.
- Never use `docker compose down -v`, `DROP OWNED`, or generic `REASSIGN OWNED` for this upgrade.


## After every migration

Runtime default privileges are fail-closed. A newly created table, sequence or function does not automatically become accessible to `django_runtime`.

Use this deployment order:

```sh
docker compose --profile migration run --rm migrate
scripts/postgres/apply-runtime-grants.sh
```

Review the grant allowlist whenever a migration introduces a new table. New `payment_*` tables must not receive runtime access until their exact required privileges have been reviewed and added.

## Backups

```sh
scripts/postgres/backup-existing-db.sh
scripts/postgres/backup-secrets.sh
```

The database backup creates a GPG-encrypted custom-format dump, a separately encrypted cluster-global roles dump (including password hashes), and SHA-256 checksums. The separate secret backup encrypts the root `.env` and `envs/dev/django/.env` files with GnuPG without writing an intermediate plaintext archive. Keep the GPG passphrase separately. Always perform a restore drill before relying on a backup.
