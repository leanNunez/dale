-- Dale database roles. No passwords live in this file. Two paths run it:
-- * Dev and CI, as a superuser on a server that trusts local connections; then create the
--   database owned by dale_owner and migrate as dale_owner:
--     psql -v ON_ERROR_STOP=1 -f db/roles.sql && createdb --owner=dale_owner dale
--     DALE_OWNER_DATABASE_URL=postgresql+psycopg://dale_owner@127.0.0.1/dale alembic upgrade head
-- * A hosted server, as its `CREATEROLE CREATEDB` role that is not a superuser (Supabase's
--   postgres): db/bootstrap.sql includes this file, sets the passwords and creates the database
--   (log D201).
-- Only a superuser may set SUPERUSER, and only a role holding REPLICATION or BYPASSRLS may set
-- those, so the ALTER ROLE leaves all three alone and the check after it raises instead when
-- any Dale role holds one (log D215). Grants on every schema (erp, brain, demo) are in
-- migrations/; dale_verifier gets none on demo.
DO $$
DECLARE
  r text;
  privileged text;
BEGIN
  FOREACH r IN ARRAY ARRAY['dale_owner', 'dale_app', 'dale_verifier'] LOOP
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('CREATE ROLE %I', r);
    END IF;
    EXECUTE format('ALTER ROLE %I LOGIN NOCREATEDB NOCREATEROLE', r);
  END LOOP;
  SELECT string_agg(rolname, ', ' ORDER BY rolname) INTO privileged FROM pg_roles
    WHERE rolname IN ('dale_owner', 'dale_app', 'dale_verifier')
      AND (rolsuper OR rolreplication OR rolbypassrls);
  IF privileged IS NOT NULL THEN
    RAISE EXCEPTION 'superuser, replication or bypassrls on Dale roles: %', privileged;
  END IF;
END
$$;

-- The verifier only reads (R11). The real guarantee is its SELECT-only grant; this setting
-- makes an accidental write fail even before the privilege check.
ALTER ROLE dale_verifier SET default_transaction_read_only = on;
