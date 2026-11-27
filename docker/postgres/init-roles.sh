#!/bin/sh
set -eu

if ! psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    -v ON_ERROR_STOP=1 -Atqc 'SELECT 1' >/dev/null 2>&1; then
    POSTGRES_USER=${LEGACY_POSTGRES_USER:-trading_bot}
    PGPASSWORD=${LEGACY_POSTGRES_PASSWORD:-local-development-only}
    export PGPASSWORD
fi

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    -v ON_ERROR_STOP=1 \
    -v database_name="$POSTGRES_DB" \
    -v migration_password="$MIGRATION_DB_PASSWORD" \
    -v application_password="$APP_DB_PASSWORD" <<'SQL'
BEGIN;
SELECT format(
    'CREATE ROLE trading_migrator LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE',
    :'migration_password'
) WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trading_migrator') \gexec
SELECT format(
    'CREATE ROLE trading_app LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE',
    :'application_password'
) WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'trading_app') \gexec
SELECT format(
    'ALTER ROLE trading_migrator LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE',
    :'migration_password'
) \gexec
SELECT format(
    'ALTER ROLE trading_app LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE',
    :'application_password'
) \gexec
SELECT format('ALTER TABLE %I.%I OWNER TO trading_migrator', n.nspname, c.relname)
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind IN ('r', 'p')
  AND pg_get_userbyid(c.relowner) = current_user \gexec
SELECT format('ALTER SEQUENCE %I.%I OWNER TO trading_migrator', n.nspname, c.relname)
FROM pg_class AS c
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind = 'S'
  AND pg_get_userbyid(c.relowner) = current_user \gexec
SELECT format(
    'ALTER %s %I.%I(%s) OWNER TO trading_migrator',
    CASE p.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END,
    n.nspname,
    p.proname,
    pg_get_function_identity_arguments(p.oid)
)
FROM pg_proc AS p
JOIN pg_namespace AS n ON n.oid = p.pronamespace
WHERE n.nspname = 'public'
  AND p.prokind IN ('f', 'p')
  AND pg_get_userbyid(p.proowner) = current_user \gexec
SELECT format('ALTER DATABASE %I OWNER TO trading_migrator', :'database_name') \gexec
ALTER SCHEMA public OWNER TO trading_migrator;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO trading_app;
SELECT format('GRANT CONNECT ON DATABASE %I TO trading_app', :'database_name') \gexec
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO trading_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO trading_app;
ALTER DEFAULT PRIVILEGES FOR ROLE trading_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO trading_app;
ALTER DEFAULT PRIVILEGES FOR ROLE trading_migrator IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO trading_app;
COMMIT;
SQL
