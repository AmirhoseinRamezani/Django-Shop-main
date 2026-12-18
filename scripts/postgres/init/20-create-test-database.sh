#!/bin/sh
set -eu

: "${POSTGRES_USER:?POSTGRES_USER is required}"
: "${POSTGRES_DB:?POSTGRES_DB is required}"

TEST_DB_NAME="test_${POSTGRES_DB}"

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    --set ON_ERROR_STOP=1 \
    --set test_db="$TEST_DB_NAME" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER django_migrator', :'test_db')
WHERE NOT EXISTS (
    SELECT 1 FROM pg_database WHERE datname = :'test_db'
)
\gexec

-- The test database inherits the same J-03 policy as the
-- application database: no PUBLIC create/temporary, no runtime
-- DDL, migrator owns the schema.
SELECT format(
    'REVOKE CREATE, TEMPORARY ON DATABASE %I FROM PUBLIC',
    :'test_db'
)
\gexec
SELECT format(
    'REVOKE ALL ON DATABASE %I FROM django_runtime',
    :'test_db'
)
\gexec
SELECT format(
    'GRANT CONNECT ON DATABASE %I TO django_runtime',
    :'test_db'
)
\gexec
SQL

# Connect to the test database and fix schema ownership/grants.
psql --username "$POSTGRES_USER" --dbname "$TEST_DB_NAME" \
    --set ON_ERROR_STOP=1 <<'SQL'
ALTER SCHEMA public OWNER TO django_migrator;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM django_runtime;
GRANT USAGE ON SCHEMA public TO django_runtime;
GRANT USAGE, CREATE ON SCHEMA public TO django_migrator;

ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator
    REVOKE ALL ON TABLES FROM PUBLIC, django_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator
    REVOKE ALL ON SEQUENCES FROM PUBLIC, django_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC, django_runtime;

ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator IN SCHEMA public
    REVOKE ALL ON TABLES FROM PUBLIC, django_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator IN SCHEMA public
    REVOKE ALL ON SEQUENCES FROM PUBLIC, django_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE django_migrator IN SCHEMA public
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC, django_runtime;
SQL