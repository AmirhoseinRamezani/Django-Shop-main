#!/bin/sh
set -eu

printf '%s\n' 'J-03 existing database upgrade: explicit operator workflow; no volume or data reset.'
printf '%s\n' 'Run preflight and create a verified backup before confirming ownership transfer.'

if [ "${J03_BACKUP_VERIFIED:-}" != "YES" ]; then
  printf 'Set J03_BACKUP_VERIFIED=YES only after a custom-format backup and restore drill are verified.\n' >&2
  exit 2
fi

# First run is read-only: inventory the existing database before creating or
# changing any application role. Bootstrap credentials remain inside db.
docker compose exec -T db sh -eu -c \
  'psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -v ON_ERROR_STOP=1 -f /dev/stdin' \
  < "$(dirname "$0")/preflight.sql"

if [ "${J03_CONFIRM_PUBLIC_SCHEMA_OWNERSHIP:-}" != "YES" ]; then
  printf '\nSTOPPED safely after role provisioning and inventory. Review the inventory.\n'
  printf 'If every non-extension object in public is application-owned, rerun with J03_CONFIRM_PUBLIC_SCHEMA_OWNERSHIP=YES.\n'
  exit 2
fi

docker compose exec -T db sh -eu -c '
  psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    --set ON_ERROR_STOP=1 \
    --set migrator_password="$DJANGO_MIGRATOR_PASSWORD" \
    --set runtime_password="$DJANGO_RUNTIME_PASSWORD" <<'"'"'SQL'"'"'
SELECT format(
    'CREATE ROLE django_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD %L',
    :'migrator_password'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_migrator')
\gexec
SELECT format(
    'CREATE ROLE django_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD %L',
    :'runtime_password'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
\gexec
ALTER ROLE django_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
ALTER ROLE django_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
ALTER ROLE django_migrator SET search_path TO public, pg_catalog;
ALTER ROLE django_runtime SET search_path TO pg_catalog, public;

SELECT format('REVOKE %I FROM %I', parent.rolname, member.rolname)
FROM pg_auth_members membership
JOIN pg_roles member ON member.oid = membership.member
JOIN pg_roles parent ON parent.oid = membership.roleid
WHERE member.rolname IN ('django_runtime', 'django_migrator')
   OR parent.rolname IN ('django_runtime', 'django_migrator')
\gexec
SELECT format('ALTER ROLE django_migrator PASSWORD %L', :'migrator_password')
\gexec
SELECT format('ALTER ROLE django_runtime PASSWORD %L', :'runtime_password')
\gexec
SQL
'

docker compose exec -T db sh -eu -c \
  'export PGPASSWORD="$POSTGRES_PASSWORD"; psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -f /dev/stdin' \
  < "$(dirname "$0")/transfer-ownership.sql"

docker compose exec -T db sh -eu -c \
  'export PGPASSWORD="$POSTGRES_PASSWORD"; psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -v app_database="$POSTGRES_DB" -f /dev/stdin' \
  < "$(dirname "$0")/grant-runtime-privileges.sql"

printf '\nOwnership transfer and runtime grants completed. Run verify-roles.sql before credential cutover.\n'
