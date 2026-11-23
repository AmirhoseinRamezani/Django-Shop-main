\set ON_ERROR_STOP on

SELECT version();
SELECT current_database(), current_user, session_user;

SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication,
       rolbypassrls, rolinherit, rolcanlogin, rolconfig
FROM pg_roles
WHERE rolname IN ('postgres', 'django_bootstrap', 'django_migrator', 'django_runtime')
   OR rolsuper
ORDER BY rolname;

SELECT member.rolname AS member, parent.rolname AS granted_role, m.admin_option
FROM pg_auth_members m
JOIN pg_roles member ON member.oid = m.member
JOIN pg_roles parent ON parent.oid = m.roleid
WHERE member.rolname IN ('django_runtime', 'django_migrator')
   OR parent.rolname IN ('django_runtime', 'django_migrator')
ORDER BY member.rolname, parent.rolname;

SELECT n.nspname AS schema_name, pg_get_userbyid(n.nspowner) AS owner,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_schema_privilege('django_runtime', n.oid, 'USAGE') ELSE false END AS runtime_usage,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_schema_privilege('django_runtime', n.oid, 'CREATE') ELSE false END AS runtime_create,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_migrator')
            THEN has_schema_privilege('django_migrator', n.oid, 'CREATE') ELSE false END AS migrator_create
FROM pg_namespace n
WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
ORDER BY n.nspname;

SELECT n.nspname AS schema_name, c.relname AS object_name,
       CASE c.relkind WHEN 'r' THEN 'table' WHEN 'p' THEN 'partitioned table'
            WHEN 'v' THEN 'view' WHEN 'm' THEN 'materialized view'
            WHEN 'S' THEN 'sequence' WHEN 'f' THEN 'foreign table'
            ELSE c.relkind::text END AS object_type,
       pg_get_userbyid(c.relowner) AS owner,
       c.relkind,
       EXISTS (SELECT 1 FROM pg_depend d
               WHERE d.classid = 'pg_class'::regclass
                 AND d.objid = c.oid AND d.deptype = 'e') AS extension_owned
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT LIKE 'pg_%'
  AND n.nspname <> 'information_schema'
  AND c.relkind IN ('r','p','v','m','S','f')
ORDER BY n.nspname, c.relkind, c.relname;

SELECT n.nspname AS schema_name, p.proname AS routine_name,
       pg_get_function_identity_arguments(p.oid) AS identity_arguments,
       CASE p.prokind WHEN 'p' THEN 'procedure' ELSE 'function' END AS routine_type,
       pg_get_userbyid(p.proowner) AS owner,
       p.prosecdef AS security_definer,
       p.proconfig AS function_settings,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_function_privilege('django_runtime', p.oid, 'EXECUTE') ELSE false END AS runtime_execute,
       EXISTS (SELECT 1 FROM pg_depend d
               WHERE d.classid = 'pg_proc'::regclass
                 AND d.objid = p.oid AND d.deptype = 'e') AS extension_owned
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname NOT LIKE 'pg_%'
  AND n.nspname <> 'information_schema'
ORDER BY n.nspname, p.proname;

SELECT n.nspname AS schema_name, t.typname AS type_name,
       t.typtype, pg_get_userbyid(t.typowner) AS owner,
       t.typrelid <> 0 AS relation_composite_type
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE n.nspname NOT LIKE 'pg_%'
  AND n.nspname <> 'information_schema'
  AND t.typtype IN ('b','c','d','e','r')
ORDER BY t.typname;

SELECT trg.tgname, rel.relname AS table_name,
       trg.tgenabled,
       pg_get_triggerdef(trg.oid, true) AS definition,
       proc.proname AS function_name,
       pg_get_userbyid(proc.proowner) AS function_owner,
       proc.prosecdef AS security_definer
FROM pg_trigger trg
JOIN pg_class rel ON rel.oid = trg.tgrelid
JOIN pg_namespace ns ON ns.oid = rel.relnamespace
JOIN pg_proc proc ON proc.oid = trg.tgfoid
WHERE NOT trg.tgisinternal
  AND ns.nspname NOT LIKE 'pg_%'
  AND ns.nspname <> 'information_schema'
ORDER BY ns.nspname, rel.relname, trg.tgname;

SELECT datname, pg_get_userbyid(datdba) AS owner,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_database_privilege('django_runtime', oid, 'CONNECT') ELSE false END AS runtime_connect,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_database_privilege('django_runtime', oid, 'CREATE') ELSE false END AS runtime_create,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_database_privilege('django_runtime', oid, 'TEMP') ELSE false END AS runtime_temp
FROM pg_database
WHERE datname = current_database();


SELECT ext.extname, ns.nspname AS schema_name,
       pg_get_userbyid(ext.extowner) AS extension_owner,
       ext.extversion
FROM pg_extension ext
JOIN pg_namespace ns ON ns.oid = ext.extnamespace
ORDER BY ext.extname;

SELECT n.nspname AS schema_name, c.relname AS table_name,
       pg_get_userbyid(c.relowner) AS owner,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_table_privilege('django_runtime', c.oid, 'SELECT') ELSE false END AS runtime_select,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_table_privilege('django_runtime', c.oid, 'INSERT') ELSE false END AS runtime_insert,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_table_privilege('django_runtime', c.oid, 'UPDATE') ELSE false END AS runtime_update,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_table_privilege('django_runtime', c.oid, 'DELETE') ELSE false END AS runtime_delete,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_table_privilege('django_runtime', c.oid, 'TRUNCATE') ELSE false END AS runtime_truncate,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_table_privilege('django_runtime', c.oid, 'REFERENCES') ELSE false END AS runtime_references,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_table_privilege('django_runtime', c.oid, 'TRIGGER') ELSE false END AS runtime_trigger
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT LIKE 'pg_%'
  AND n.nspname <> 'information_schema'
  AND c.relkind IN ('r','p','v','m','f')
ORDER BY n.nspname, c.relname;

SELECT n.nspname AS schema_name, c.relname AS sequence_name,
       pg_get_userbyid(c.relowner) AS owner,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_sequence_privilege('django_runtime', c.oid, 'USAGE') ELSE false END AS runtime_usage,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_sequence_privilege('django_runtime', c.oid, 'SELECT') ELSE false END AS runtime_select,
       CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'django_runtime')
            THEN has_sequence_privilege('django_runtime', c.oid, 'UPDATE') ELSE false END AS runtime_update
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT LIKE 'pg_%'
  AND n.nspname <> 'information_schema'
  AND c.relkind = 'S'
ORDER BY c.relname;


SELECT grantee, table_schema, table_name, column_name, privilege_type, is_grantable
FROM information_schema.column_privileges
WHERE table_schema NOT LIKE 'pg_%'
  AND table_schema <> 'information_schema'
  AND grantee IN ('PUBLIC', 'django_runtime', 'django_migrator')
ORDER BY grantee, table_name, column_name, privilege_type;
