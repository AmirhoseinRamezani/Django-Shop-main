# TARGET J-03 — PostgreSQL Role Separation Runbook

## Role contract

| Role | Responsibility | Runtime use |
|---|---|---|
| Bootstrap (`PG_BOOTSTRAP_USER`) | Cluster/database administration and reviewed ownership transfer | Never in Django |
| `django_migrator` | Own application objects and execute Django DDL migrations | One-shot migration service only |
| `django_runtime` | Application DML and sequence access | Backend and application management commands |

`django_runtime` and `django_migrator` are `NOINHERIT`, `NOSUPERUSER`, `NOCREATEDB`, `NOCREATEROLE`, `NOREPLICATION`, and `NOBYPASSRLS`. No membership is granted between them.

## Configuration

1. Copy `.env.example` to `.env`. The example is development-oriented (`DEBUG=True`); set `DEBUG=False`, secure `ALLOWED_HOSTS`, and production SSL/secrets before production deployment.
2. For an existing volume, set `PG_BOOTSTRAP_USER` and `PG_BOOTSTRAP_PASSWORD` to the existing cluster login; `POSTGRES_*` changes do not rotate credentials in an initialized data directory.
3. Set distinct, high-entropy migrator/runtime passwords.
4. Keep `envs/dev/django/.env` for Django application secrets only. Do not put bootstrap or migrator credentials there.
5. Never commit `.env`. Production should inject secrets from a secret manager or container secret files.

## Effective privilege matrix

| Capability | Bootstrap | Migrator | Runtime |
|---|---|---|---|
| Create database / roles | Yes (DBA only) | No | No |
| Own application schema/objects | Only during bootstrap/transfer | Yes | No |
| DDL / trigger / function changes | Yes | Yes, within application schema | No |
| Business table SELECT/INSERT/UPDATE/DELETE | Yes | Owner | Yes |
| Framework metadata | Yes | Owner | `django_migrations`, `django_content_type`, `auth_permission`, `django_site`: SELECT; `django_admin_log`: SELECT/INSERT |
| Sessions | Yes | Owner | CRUD |
| Sequences | Yes | Owner | USAGE/SELECT/UPDATE only for insertable tables |
| TRUNCATE | Yes | Owner | No on application DB; test DB only |
| Function EXECUTE | Yes | Owner | No on application-owned routines |

Bootstrap is the existing PostgreSQL administrator and must never be placed in a Django process. Migrator is a non-superuser schema owner with no `CREATEDB`/`CREATEROLE`. Runtime is non-owner, non-superuser, `NOINHERIT`, has no role memberships, and receives no schema/database CREATE, TEMP, TRUNCATE, TRIGGER, REFERENCES or function EXECUTE grants.

## Fresh installation

```sh
docker compose up -d db
docker compose --profile migration run --rm migrate
scripts/postgres/apply-runtime-grants.sh
docker compose up -d backend
```

The init script creates roles only for an empty PostgreSQL data directory. The existing bind mount `./postgres/data` is preserved. Do not run `docker compose down -v`.

## Existing database: safe cutover

1. Put the application in maintenance/read-only mode and stop the backend: `docker compose stop backend`.
2. Update the root `.env`, then recreate only the DB container to inject the new environment: `docker compose up -d --force-recreate db`. The existing `./postgres/data` bind mount is preserved; this is not a volume reset. Wait for PostgreSQL health before continuing.
3. Capture pre-change ownership: `scripts/postgres/capture-ownership.sh`. Keep the generated SQL outside Git.
4. Create a custom-format database backup and cluster-global role backup: `scripts/postgres/backup-existing-db.sh ./backups/django_shop_pre_j03.dump.gpg`. The globals file contains password hashes; keep both encrypted files and their passphrases protected separately.
5. Validate archive structure with `pg_restore --list` (the script does this). Restore the database and globals into a separate disposable PostgreSQL instance and verify role membership, ownership, row counts and application checks. Never restore over the source DB for the drill.
6. Run `scripts/postgres/preflight.sql` with the current bootstrap account. Review every schema/object/owner, extension dependency, role membership, privilege and trigger/function definition. This implementation's transfer script is deliberately limited to non-extension application objects in `public`. Stop if `public` contains objects owned by another application or any unreviewed object.
7. Run the upgrade script with explicit confirmations:

   ```sh
   J03_BACKUP_VERIFIED=YES J03_CONFIRM_PUBLIC_SCHEMA_OWNERSHIP=YES scripts/postgres/upgrade-existing-db.sh
   ```

   It provisions/normalizes roles, prints a fresh preflight inventory, transfers reviewed `public` object ownership, and applies runtime grants. It does not drop/recreate a database, table, sequence, volume or role. It resets `django_migrator` and `django_runtime` passwords to the values supplied to the DB container; ensure the values in `.env` are the intended cutover credentials.
8. Run `scripts/postgres/verify-roles.sql` using bootstrap. Confirm all application tables, sequences, types and functions have the intended owner and the financial triggers remain enabled.
9. Run migrations as migrator, apply the reviewed runtime grants as bootstrap, then start the runtime backend:

   ```sh
   docker compose --profile migration run --rm migrate
   scripts/postgres/apply-runtime-grants.sh
   docker compose up -d backend
   ```

10. Verify `current_user = django_runtime`, run smoke tests, then resume traffic. Retain the old bootstrap credential until the cutover is fully verified.

### Backup and rollback

For routine backups, run `scripts/postgres/backup-existing-db.sh` to create a timestamped GPG-encrypted custom-format database dump, a separately encrypted cluster-global roles dump, and SHA-256 checksums. The globals dump contains password hashes and is encrypted separately. Run `scripts/postgres/backup-secrets.sh` separately to create a GPG-encrypted archive of `.env` and `envs/dev/django/.env`; keep its passphrase in a separate password manager or offline recovery location. Neither archive replaces a restore drill.\n\nThe pre-change ownership inventory is emitted as SQL under `scripts/postgres/state/rollback_ownership.sql` and is ignored by Git. If ownership rollback is required, review it first, ensure the original owner roles still exist, then run `J03_CONFIRM_OWNERSHIP_ROLLBACK=YES scripts/postgres/rollback-ownership.sh`. It restores the recorded owners only; it does not restore grants or data. Restore the backup only under an approved recovery procedure because it can discard writes made after the dump.

## Test database lifecycle

Runtime must not have `CREATEDB`. Create the dedicated test database as bootstrap, assign schema ownership/default privileges, and migrate it as migrator:

```sh
scripts/postgres/prepare-test-db.sh
scripts/postgres/prepare-security-db.sh
docker compose exec backend pytest -q
```

`pytest.ini` enables `--reuse-db`. The test DB is never dropped by the provisioning script. To incorporate a new migration, rerun `prepare-test-db.sh`; it executes the migration service against `test_<PGDB_NAME>`. The `test_<PGDB_NAME>` database grants `TRUNCATE` to `django_runtime` only to support Django's transactional test cleanup. The separate `security_<PGDB_NAME>` database uses the exact application runtime grants with no TRUNCATE; security tests open a second connection with the real runtime credential to this isolated database. No security probe executes DDL against the application data database.

## Verification commands

```sh
docker compose config --quiet
docker compose exec backend python manage.py check
docker compose exec backend python manage.py makemigrations --check --dry-run
docker compose --profile migration run --rm migrate python manage.py migrate --plan
docker compose exec backend pytest -q
```

For catalog verification, run `preflight.sql` and `verify-roles.sql` as bootstrap. The Django backend must never receive `PG_BOOTSTRAP_PASSWORD` or `DJANGO_MIGRATOR_PASSWORD`.

## Privilege boundary and known limitation

`django_migrator` uses `search_path=public, pg_catalog` so unqualified Django migration DDL resolves in `public`; `django_runtime` uses `search_path=pg_catalog, public` to prioritize system objects. Configure `PGDB_SSLMODE=require` (preferably `verify-full` with a trusted root certificate) for remote production PostgreSQL; the local Compose default is `prefer`. No PgBouncer service is present in this repository. If transaction pooling is introduced, revalidate Django persistent connections and session-state assumptions; use a compatible `CONN_MAX_AGE` policy. Runtime receives CRUD on ordinary business tables, SELECT/INSERT/UPDATE (no DELETE) on `order_ordermodel`, `payment_paymentmodel`, `payment_paymentattempt`, `payment_refund` and `payment_paymentresolution`, SELECT/INSERT (append-only) on `payment_gatewaylog`, SELECT-only on `django_migrations`, `django_content_type`, `auth_permission` and `django_site`, SELECT/INSERT on append-only `django_admin_log`, and CRUD on `django_session`. Sequence USAGE/SELECT/UPDATE is granted only for sequences attached to tables on which runtime has INSERT permission. Default privileges are fail-closed: new tables, sequences and functions created by `django_migrator` do not automatically grant access to `django_runtime` or PUBLIC. After every migration, run `scripts/postgres/apply-runtime-grants.sh` to reapply the reviewed per-object allowlist. New `payment_*` tables remain inaccessible until their explicit policy is added. Review new framework tables whenever migrations introduce them. Runtime has no TRUNCATE, TRIGGER, schema CREATE, database CREATE, ownership or DDL privileges. Trigger functions remain `SECURITY INVOKER`; the three financial trigger functions do not grant EXECUTE to PUBLIC/runtime. Trigger execution itself does not require runtime EXECUTE on the trigger function.

This does **not** create a database-level lifecycle authorization boundary for columns that runtime is allowed to UPDATE. Runtime can still issue direct SQL to update any column covered by its table-level UPDATE grant. J-02 ORM/repository guards remain application-level protection. A database-enforced lifecycle boundary would require a separately approved architecture (for example, column-specific grants plus narrowly scoped write procedures and a dedicated persistence identity). Do not claim J-02 is database-secure as a result of J-03.

## Credential rotation

Rotate one role at a time. Set the new role password through a protected bootstrap session using a secret-safe input method, update the corresponding secret source, recreate only the dependent service, verify new connections, drain old pooled connections, then retire the previous secret. Bootstrap rotation is a separate DBA change. Never log password values or place them in command history.
