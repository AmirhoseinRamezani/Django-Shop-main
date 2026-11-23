\set ON_ERROR_STOP on

-- ============================================================
-- J-03 PostgreSQL runtime privilege policy
--
-- Execute as the bootstrap administrator after migrations and
-- ownership transfer. The migrator owns application objects.
--
-- Runtime access is explicit and fail-closed:
--   * ordinary application tables: CRUD
--   * Order/Payment financial tables: SELECT, INSERT, UPDATE
--   * payment_gatewaylog: SELECT, INSERT
--   * selected Django metadata: SELECT only
--   * django_admin_log: SELECT, INSERT
--   * django_session: CRUD
--   * no runtime DDL, TRUNCATE, REFERENCES, or TRIGGER
--   * no automatic privileges on future objects
-- ============================================================


-- 1. Database and schema boundary
REVOKE CREATE, TEMPORARY ON DATABASE :"app_database" FROM PUBLIC;
REVOKE ALL PRIVILEGES ON DATABASE :"app_database" FROM django_runtime;
GRANT CONNECT ON DATABASE :"app_database" TO django_runtime;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE ALL PRIVILEGES ON SCHEMA public FROM django_runtime;
GRANT USAGE ON SCHEMA public TO django_runtime;
GRANT USAGE, CREATE ON SCHEMA public TO django_migrator;


-- 2. Remove previous table-level grants from PUBLIC and runtime.
-- Only migrator-owned application objects are managed here.
SELECT format(
    'REVOKE ALL PRIVILEGES ON TABLE %I.%I FROM PUBLIC, django_runtime',
    n.nspname,
    c.relname
)
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND pg_get_userbyid(c.relowner) = 'django_migrator'
\gexec


-- Remove prior column-level grants as well. Table-level revokes do
-- not remove independently granted column privileges.
SELECT format(
    'REVOKE %s (%I) ON TABLE %I.%I FROM %s',
    cp.privilege_type,
    cp.column_name,
    cp.table_schema,
    cp.table_name,
    CASE
        WHEN cp.grantee = 'PUBLIC' THEN 'PUBLIC'
        ELSE format('%I', cp.grantee)
    END
)
FROM information_schema.column_privileges AS cp
JOIN pg_class AS c ON c.relname = cp.table_name
JOIN pg_namespace AS n
  ON n.oid = c.relnamespace
 AND n.nspname = cp.table_schema
WHERE cp.table_schema = 'public'
  AND cp.grantee IN ('PUBLIC', 'django_runtime')
  AND pg_get_userbyid(c.relowner) = 'django_migrator'
\gexec


-- 3. Ordinary application tables.
-- Exclude Django/auth framework tables, Order's financial aggregate,
-- and every payment table. Those receive separate explicit policies.
SELECT format(
    'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE %I.%I TO django_runtime',
    n.nspname,
    c.relname
)
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p')
  AND left(c.relname, 7) <> 'django_'
  AND left(c.relname, 5) <> 'auth_'
  AND left(c.relname, 8) <> 'payment_'
  AND c.relname <> 'order_ordermodel'
  AND pg_get_userbyid(c.relowner) = 'django_migrator'
\gexec


-- 4. Financial aggregates and records.
-- Runtime cannot DELETE financial records.
SELECT format(
    'GRANT SELECT, INSERT, UPDATE ON TABLE %I.%I TO django_runtime',
    n.nspname,
    c.relname
)
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p')
  AND c.relname IN (
      'order_ordermodel',
      'payment_paymentmodel',
      'payment_paymentattempt',
      'payment_refund',
      'payment_paymentresolution'
  )
  AND pg_get_userbyid(c.relowner) = 'django_migrator'
\gexec


-- Gateway logs are append-only from the runtime identity.
SELECT format(
    'GRANT SELECT, INSERT ON TABLE %I.%I TO django_runtime',
    n.nspname,
    c.relname
)
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p')
  AND c.relname = 'payment_gatewaylog'
  AND pg_get_userbyid(c.relowner) = 'django_migrator'
\gexec


-- 5. Django framework tables.
SELECT format(
    'GRANT SELECT ON TABLE %I.%I TO django_runtime',
    n.nspname,
    c.relname
)
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p')
  AND c.relname IN (
      'django_migrations',
      'django_content_type',
      'auth_permission',
      'django_site'
  )
  AND pg_get_userbyid(c.relowner) = 'django_migrator'
\gexec


SELECT format(
    'GRANT SELECT, INSERT ON TABLE %I.%I TO django_runtime',
    n.nspname,
    c.relname
)
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p')
  AND c.relname = 'django_admin_log'
  AND pg_get_userbyid(c.relowner) = 'django_migrator'
\gexec


SELECT format(
    'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE %I.%I TO django_runtime',
    n.nspname,
    c.relname
)
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p')
  AND c.relname = 'django_session'
  AND pg_get_userbyid(c.relowner) = 'django_migrator'
\gexec


-- 6. Sequence privileges.
-- First revoke all previous runtime/PUBLIC sequence grants.
SELECT format(
    'REVOKE ALL PRIVILEGES ON SEQUENCE %I.%I FROM PUBLIC, django_runtime',
    n.nspname,
    c.relname
)
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind = 'S'
  AND pg_get_userbyid(c.relowner) = 'django_migrator'
\gexec


-- Grant sequence access only when the owning table permits INSERT.
-- Framework metadata tables that are read-only are intentionally excluded.
SELECT format(
    'GRANT USAGE, SELECT, UPDATE ON SEQUENCE %I.%I TO django_runtime',
    sequence_schema.nspname,
    seq.relname
)
FROM pg_class AS seq
JOIN pg_namespace AS sequence_schema
  ON sequence_schema.oid = seq.relnamespace
JOIN pg_depend AS dependency
  ON dependency.classid = 'pg_class'::regclass
 AND dependency.objid = seq.oid
 AND dependency.refclassid = 'pg_class'::regclass
 AND dependency.deptype IN ('a', 'i')
JOIN pg_class AS owning_table
  ON owning_table.oid = dependency.refobjid
WHERE sequence_schema.nspname = 'public'
  AND seq.relkind = 'S'
  AND owning_table.relkind IN ('r', 'p')
  AND pg_get_userbyid(seq.relowner) = 'django_migrator'
  AND (
      (
          left(owning_table.relname, 7) <> 'django_'
          AND left(owning_table.relname, 5) <> 'auth_'
          AND left(owning_table.relname, 8) <> 'payment_'
          AND owning_table.relname <> 'order_ordermodel'
      )
      OR owning_table.relname IN (
          'order_ordermodel',
          'payment_paymentmodel',
          'payment_paymentattempt',
          'payment_refund',
          'payment_paymentresolution',
          'payment_gatewaylog',
          'django_admin_log',
          'django_session'
      )
  )
\gexec


-- 7. Revoke direct EXECUTE on migrator-owned application routines.
-- Installed trigger invocation does not require the caller to have
-- direct EXECUTE permission on the trigger function.
SELECT format(
    'REVOKE EXECUTE ON FUNCTION %I.%I(%s) FROM PUBLIC, django_runtime',
    n.nspname,
    p.proname,
    pg_get_function_identity_arguments(p.oid)
)
FROM pg_proc AS p
JOIN pg_namespace AS n ON n.oid = p.pronamespace
WHERE n.nspname = 'public'
  AND p.prokind = 'f'
  AND pg_get_userbyid(p.proowner) = 'django_migrator'
\gexec


-- 8. Fail-closed defaults for objects created by django_migrator.
-- No future table, sequence, or function becomes runtime-accessible
-- merely because a migration created it.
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

-- ============================================================
-- END
-- ============================================================
