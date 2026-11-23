\set ON_ERROR_STOP on

SELECT current_user, session_user, current_database();

SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication,
       rolbypassrls, rolinherit, rolcanlogin, rolconfig
FROM pg_roles
WHERE rolname IN ('django_migrator', 'django_runtime')
ORDER BY rolname;

SELECT member.rolname AS member, parent.rolname AS granted_role, m.admin_option
FROM pg_auth_members m
JOIN pg_roles member ON member.oid = m.member
JOIN pg_roles parent ON parent.oid = m.roleid
WHERE member.rolname IN ('django_runtime', 'django_migrator')
   OR parent.rolname IN ('django_runtime', 'django_migrator');

SELECT n.nspname, c.relname, c.relkind, pg_get_userbyid(c.relowner) AS owner,
       has_table_privilege('django_runtime', c.oid, 'SELECT') AS can_select,
       has_table_privilege('django_runtime', c.oid, 'INSERT') AS can_insert,
       has_table_privilege('django_runtime', c.oid, 'UPDATE') AS can_update,
       has_table_privilege('django_runtime', c.oid, 'DELETE') AS can_delete,
       has_table_privilege('django_runtime', c.oid, 'TRUNCATE') AS can_truncate,
       has_table_privilege('django_runtime', c.oid, 'TRIGGER') AS can_trigger
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind IN ('r','p','v','m','f')
ORDER BY c.relname;

SELECT n.nspname, c.relname AS sequence_name,
       pg_get_userbyid(c.relowner) AS owner,
       has_sequence_privilege('django_runtime', c.oid, 'USAGE') AS can_use,
       has_sequence_privilege('django_runtime', c.oid, 'SELECT') AS can_select,
       has_sequence_privilege('django_runtime', c.oid, 'UPDATE') AS can_update
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relkind = 'S'
ORDER BY c.relname;

SELECT p.proname, pg_get_function_identity_arguments(p.oid) AS arguments,
       pg_get_userbyid(p.proowner) AS owner, p.prosecdef AS security_definer,
       p.proconfig AS function_settings,
       has_function_privilege('django_runtime', p.oid, 'EXECUTE') AS runtime_execute
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public'
ORDER BY p.proname;

SELECT t.tgname, c.relname AS table_name, t.tgenabled,
       pg_get_triggerdef(t.oid, true) AS trigger_definition
FROM pg_trigger t
JOIN pg_class c ON c.oid = t.tgrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE NOT t.tgisinternal AND n.nspname = 'public'
ORDER BY c.relname, t.tgname;


SELECT grantee, table_schema, table_name, column_name, privilege_type, is_grantable
FROM information_schema.column_privileges
WHERE table_schema = 'public'
  AND grantee IN ('PUBLIC', 'django_runtime', 'django_migrator')
ORDER BY grantee, table_name, column_name, privilege_type;
