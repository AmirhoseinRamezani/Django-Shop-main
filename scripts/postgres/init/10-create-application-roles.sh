#!/bin/sh
set -eu

: "${DJANGO_MIGRATOR_PASSWORD:?DJANGO_MIGRATOR_PASSWORD is required for a fresh database}"
: "${DJANGO_RUNTIME_PASSWORD:?DJANGO_RUNTIME_PASSWORD is required for a fresh database}"

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    --set ON_ERROR_STOP=1 \
    --set migrator_password="$DJANGO_MIGRATOR_PASSWORD" \
    --set runtime_password="$DJANGO_RUNTIME_PASSWORD" \
    --set app_database="$POSTGRES_DB" <<'SQL'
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

ALTER ROLE django_migrator
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
ALTER ROLE django_runtime
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;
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

ALTER SCHEMA public OWNER TO django_migrator;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM django_runtime;
GRANT USAGE ON SCHEMA public TO django_runtime;
GRANT USAGE, CREATE ON SCHEMA public TO django_migrator;

REVOKE CREATE, TEMPORARY ON DATABASE :"app_database" FROM PUBLIC;
REVOKE ALL ON DATABASE :"app_database" FROM django_runtime;
GRANT CONNECT ON DATABASE :"app_database" TO django_runtime;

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
