#!/bin/sh
set -eu

MAIN_DB="$(docker compose exec -T db printenv POSTGRES_DB | tr -d '\r\n')"
BOOTSTRAP_USER="$(docker compose exec -T db printenv POSTGRES_USER | tr -d '\r\n')"
SECURITY_DB="security_${MAIN_DB}"

# Create an isolated database for direct-SQL privilege probes.
docker compose exec -T db psql \
  --username "$BOOTSTRAP_USER" \
  --dbname "$MAIN_DB" \
  --set ON_ERROR_STOP=1 \
  --set security_db="$SECURITY_DB" \
  --file /dev/stdin <<'SQL'
SELECT format('CREATE DATABASE %I OWNER %I', :'security_db', 'django_migrator')
WHERE NOT EXISTS (
    SELECT 1 FROM pg_database WHERE datname = :'security_db'
)
\gexec
SQL

docker compose exec -T db psql \
  --username "$BOOTSTRAP_USER" \
  --dbname "$SECURITY_DB" \
  --set ON_ERROR_STOP=1 \
  --set security_db="$SECURITY_DB" \
  --file /dev/stdin <<'SQL'
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM django_runtime;
GRANT USAGE ON SCHEMA public TO django_runtime;
GRANT USAGE, CREATE ON SCHEMA public TO django_migrator;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator IN SCHEMA public
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE ON TABLES TO django_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator IN SCHEMA public
    GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO django_runtime;
SQL

docker compose exec -T db psql \
  --username "$BOOTSTRAP_USER" \
  --dbname "$SECURITY_DB" \
  --set ON_ERROR_STOP=1 \
  --file /dev/stdin < "$(dirname "$0")/transfer-ownership.sql"

docker compose --profile migration run --rm -e PGDB_NAME="$SECURITY_DB" migrate
"$(dirname "$0")/apply-runtime-grants.sh" "$SECURITY_DB"

printf 'Security database prepared: %s\n' "$SECURITY_DB"
printf 'It is isolated from application data and has no runtime TRUNCATE grant.\n'
