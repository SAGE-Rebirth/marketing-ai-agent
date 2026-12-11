#!/bin/sh
# Create or upgrade the tables in Temporal's two databases (db-roles.sh makes the databases). Safe to run every time.
set -eu
sql() { db=$1; shift; temporal-sql-tool --plugin postgres12 --ep "$POSTGRES_SEEDS" -p 5432 -u "$POSTGRES_USER" --db "$db" "$@"; }
for db in temporal temporal_visibility; do
  dir=$([ $db = temporal ] && echo temporal || echo visibility)
  sql $db setup-schema -v 0.0 || true       # already set up
  sql $db update-schema -d /etc/temporal/schema/postgresql/v12/$dir/versioned
done
