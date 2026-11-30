#!/bin/sh
# First start of the database volume only (the Postgres image runs this once, as the superuser):
# creates the Dale roles from db/roles.sql, sets their passwords from the environment of
# /etc/dale/db.env, and creates the database owned by dale_owner (design §9).
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres -f /dale/roles.sql
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<'SQL'
\getenv owner_password DALE_OWNER_PASSWORD
\getenv app_password DALE_APP_PASSWORD
\getenv verifier_password DALE_VERIFIER_PASSWORD
ALTER ROLE dale_owner PASSWORD :'owner_password';
ALTER ROLE dale_app PASSWORD :'app_password';
ALTER ROLE dale_verifier PASSWORD :'verifier_password';
SQL
createdb --username "$POSTGRES_USER" --owner=dale_owner dale
