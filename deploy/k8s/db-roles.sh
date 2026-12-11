#!/bin/sh
# Create the two limited database logins. Safe to run every time.
#   shortforge_app: the app. Reads and writes data; can't alter tables or the audit log (db.py grants this).
#   temporal:       Temporal. Can't open our database at all.
# The superuser is used only here and to migrate.
set -eu
export PGHOST="$POSTGRES_SEEDS" PGUSER="$POSTGRES_USER" PGPASSWORD="$SQL_PASSWORD"
q() { psql -v ON_ERROR_STOP=1 -qAt "$@"; }
until pg_isready -q; do sleep 1; done
# \gexec runs each row it is given, so "select a statement, where it is needed" means "if needed".
q -d postgres -v pw="$TEMPORAL_DB_PASSWORD" -v app_pw="$APP_DB_PASSWORD" <<'SQL'
SELECT 'CREATE ROLE temporal LOGIN' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'temporal')\gexec
ALTER ROLE temporal LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'pw';
SELECT 'CREATE ROLE shortforge_app LOGIN' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'shortforge_app')\gexec
ALTER ROLE shortforge_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'app_pw';
SELECT 'CREATE DATABASE ' || d FROM unnest(ARRAY['temporal', 'temporal_visibility']) d
  WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = d)\gexec
ALTER DATABASE temporal OWNER TO temporal;
ALTER DATABASE temporal_visibility OWNER TO temporal;
REVOKE CONNECT ON DATABASE shortforge, postgres FROM PUBLIC;
GRANT CONNECT ON DATABASE shortforge TO shortforge_app;
SQL
for db in temporal temporal_visibility; do # hand over anything an older install created
  q -d $db <<'SQL'
ALTER SCHEMA public OWNER TO temporal;
SELECT format('ALTER %s public.%I OWNER TO temporal', CASE relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW' ELSE 'TABLE' END, relname)
  FROM pg_class c WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p', 'v', 'S')
  AND relowner <> 'temporal'::regrole AND NOT EXISTS (SELECT FROM pg_depend WHERE objid = c.oid AND deptype IN ('a', 'i', 'e'))\gexec
SELECT format('ALTER FUNCTION %s OWNER TO temporal', p.oid::regprocedure) FROM pg_proc p
  WHERE pronamespace = 'public'::regnamespace AND proowner <> 'temporal'::regrole
  AND NOT EXISTS (SELECT FROM pg_depend WHERE objid = p.oid AND deptype = 'e')\gexec
SQL
done
