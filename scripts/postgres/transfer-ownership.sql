\set ON_ERROR_STOP on

-- Scope is deliberately restricted to the reviewed application schema public.
-- Run only after saving the output of inventory.sql and reviewing every object.
-- Extension-owned objects are excluded. Database ownership is not changed.

SELECT format('ALTER SCHEMA %I OWNER TO django_migrator', 'public')
\gexec

SELECT format('ALTER %s %I.%I OWNER TO django_migrator',
       CASE c.relkind WHEN 'v' THEN 'VIEW'
            WHEN 'm' THEN 'MATERIALIZED VIEW'
            WHEN 'S' THEN 'SEQUENCE'
            WHEN 'f' THEN 'FOREIGN TABLE'
            ELSE 'TABLE' END,
       n.nspname, c.relname)
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r','p','v','m','S','f')
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_class'::regclass
        AND d.objid = c.oid AND d.deptype = 'e'
  )
  AND pg_get_userbyid(c.relowner) <> 'django_migrator'
ORDER BY c.relkind, c.relname
\gexec

SELECT format('ALTER %s %I.%I(%s) OWNER TO django_migrator',
       CASE p.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END,
       n.nspname, p.proname, pg_get_function_identity_arguments(p.oid))
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public'
  AND p.prokind IN ('f','p','w')
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_proc'::regclass
        AND d.objid = p.oid AND d.deptype = 'e'
  )
  AND pg_get_userbyid(p.proowner) <> 'django_migrator'
ORDER BY p.proname, pg_get_function_identity_arguments(p.oid)
\gexec

SELECT format('ALTER DOMAIN %I.%I OWNER TO django_migrator', n.nspname, t.typname)
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE n.nspname = 'public' AND t.typtype = 'd'
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_type'::regclass
        AND d.objid = t.oid AND d.deptype = 'e'
  )
  AND pg_get_userbyid(t.typowner) <> 'django_migrator'
ORDER BY t.typname
\gexec

SELECT format('ALTER TYPE %I.%I OWNER TO django_migrator', n.nspname, t.typname)
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE n.nspname = 'public' AND (t.typtype IN ('e','r') OR (t.typtype = 'b' AND t.typelem = 0 AND t.typrelid = 0))
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_type'::regclass
        AND d.objid = t.oid AND d.deptype = 'e'
  )
  AND pg_get_userbyid(t.typowner) <> 'django_migrator'
ORDER BY t.typname
\gexec

SELECT format('ALTER AGGREGATE %I.%I(%s) OWNER TO django_migrator',
       n.nspname, p.proname, pg_get_function_identity_arguments(p.oid))
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public' AND p.prokind = 'a'
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_proc'::regclass
        AND d.objid = p.oid AND d.deptype = 'e'
  )
  AND pg_get_userbyid(p.proowner) <> 'django_migrator'
ORDER BY p.proname, pg_get_function_identity_arguments(p.oid)
\gexec

SELECT format('ALTER TYPE %I.%I OWNER TO django_migrator', n.nspname, t.typname)
FROM pg_type t
JOIN pg_namespace n ON n.oid = t.typnamespace
JOIN pg_class composite_relation ON composite_relation.oid = t.typrelid
WHERE n.nspname = 'public'
  AND t.typtype = 'c'
  AND composite_relation.relkind = 'c'
  AND NOT EXISTS (
      SELECT 1 FROM pg_depend d
      WHERE d.classid = 'pg_type'::regclass
        AND d.objid = t.oid AND d.deptype = 'e'
  )
  AND pg_get_userbyid(t.typowner) <> 'django_migrator'
ORDER BY t.typname
\gexec
