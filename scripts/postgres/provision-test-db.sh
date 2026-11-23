#!/bin/sh
set -eu

MAIN_DB="$(docker compose exec -T db printenv POSTGRES_DB | tr -d '\r\n')"
BOOTSTRAP_USER="$(docker compose exec -T db printenv POSTGRES_USER | tr -d '\r\n')"
TEST_DB="test_${MAIN_DB}"

# Create the database outside a nested shell heredoc. The previous nested
# quoting caused the SQL string literals to be stripped before psql received
# the statement.
docker compose exec -T db psql \
  --username "$BOOTSTRAP_USER" \
  --dbname "$MAIN_DB" \
  --set ON_ERROR_STOP=1 \
  --set test_db="$TEST_DB" \
  --file /dev/stdin <<'SQL'
SELECT format('CREATE DATABASE %I OWNER %I', :'test_db', 'django_migrator')
WHERE NOT EXISTS (
    SELECT 1 FROM pg_database WHERE datname = :'test_db'
)
\gexec
SQL

docker compose exec -T db psql \
  --username "$BOOTSTRAP_USER" \
  --dbname "$TEST_DB" \
  --set ON_ERROR_STOP=1 \
  --set test_db="$TEST_DB" \
  --file /dev/stdin <<'SQL'
REVOKE CREATE, TEMPORARY ON DATABASE :"test_db" FROM PUBLIC;
REVOKE ALL ON DATABASE :"test_db" FROM django_runtime;
GRANT CONNECT ON DATABASE :"test_db" TO django_runtime;
ALTER SCHEMA public OWNER TO django_migrator;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM django_runtime;
GRANT USAGE ON SCHEMA public TO django_runtime;
GRANT USAGE, CREATE ON SCHEMA public TO django_migrator;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator IN SCHEMA public
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLES TO django_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator IN SCHEMA public
    GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO django_runtime;
SQL

# Existing tables/sequences, if any, are normalized to the migrator owner.
docker compose exec -T db psql \
  --username "$BOOTSTRAP_USER" \
  --dbname "$TEST_DB" \
  --set ON_ERROR_STOP=1 \
  --file /dev/stdin < "$(dirname "$0")/transfer-ownership.sql"

docker compose exec -T db psql \
  --username "$BOOTSTRAP_USER" \
  --dbname "$TEST_DB" \
  --set ON_ERROR_STOP=1 \
  --file /dev/stdin <<'SQL'
SELECT format(
    'GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLE %I.%I TO django_runtime',
    schemaname,
    tablename
)
FROM pg_tables
WHERE schemaname = 'public'
\gexec

SELECT format(
    'GRANT USAGE, SELECT, UPDATE ON SEQUENCE %I.%I TO django_runtime',
    sequence_schema,
    sequence_name
)
FROM information_schema.sequences
WHERE sequence_schema = 'public'
\gexec
SQL

printf 'Test database is present. It is never dropped or recreated by this script. Runtime TRUNCATE is granted only in this isolated test database.\n'