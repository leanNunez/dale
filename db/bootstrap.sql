-- Dale's roles, their passwords and the database on a hosted PostgreSQL 16+ (log D201, D216, D217),
-- run once by its `CREATEROLE CREATEDB` role that is not a superuser (Supabase's postgres) with
-- psql 15+ (\getenv). Passwords come from the environment, never from this file:
--   DALE_OWNER_PASSWORD=… DALE_APP_PASSWORD=… DALE_VERIFIER_PASSWORD=… \
--     psql -X -d postgres -v dbname=dale -f db/bootstrap.sql
-- Then migrate as dale_owner (log D202). The dev and CI path runs db/roles.sql alone.
\set ON_ERROR_STOP on
\getenv owner_password DALE_OWNER_PASSWORD
\getenv app_password DALE_APP_PASSWORD
\getenv verifier_password DALE_VERIFIER_PASSWORD
\if :{?dbname}
\else
  \set dbname dale
\endif

-- Refuse before any change while a password is unset or empty. Each one is checked alone and
-- only once it is set, so no statement that can fail holds a password (log D217).
\if :{?owner_password}
  SELECT :'owner_password' = '' AS missing \gset
\else
  \set missing true
\endif
\if :missing
  DO $$ BEGIN RAISE EXCEPTION 'set DALE_OWNER_PASSWORD'; END $$;
\endif
\if :{?app_password}
  SELECT :'app_password' = '' AS missing \gset
\else
  \set missing true
\endif
\if :missing
  DO $$ BEGIN RAISE EXCEPTION 'set DALE_APP_PASSWORD'; END $$;
\endif
\if :{?verifier_password}
  SELECT :'verifier_password' = '' AS missing \gset
\else
  \set missing true
\endif
\if :missing
  DO $$ BEGIN RAISE EXCEPTION 'set DALE_VERIFIER_PASSWORD'; END $$;
\endif

\ir roles.sql
ALTER ROLE dale_owner PASSWORD :'owner_password';
ALTER ROLE dale_app PASSWORD :'app_password';
ALTER ROLE dale_verifier PASSWORD :'verifier_password';

-- A role that is not a superuser may create a database only for a role it can SET ROLE to.
-- The membership lasts for that statement alone, failed or not (a rerun over an existing
-- database fails): the creator keeps only the ADMIN OPTION that creating the roles gave it.
GRANT dale_owner TO CURRENT_USER WITH INHERIT FALSE, SET TRUE;
\set ON_ERROR_STOP off
CREATE DATABASE :"dbname" OWNER dale_owner;
\set create_failed :ERROR
\set ON_ERROR_STOP on
REVOKE dale_owner FROM CURRENT_USER;
\if :create_failed
  DO $$ BEGIN RAISE EXCEPTION 'CREATE DATABASE failed (above); the membership is revoked'; END $$;
\endif
