#!/bin/sh
# Create .env with random secrets. On later runs, only adds secrets that are missing.
set -eu
umask 077
[ -f .env ] || { sed -e 's/[[:space:]]*#.*$//' .env.example > .env; echo "Created .env"; }
need() { # name, prefix
  grep -q "^$1=." .env && return 0
  sed "/^$1=/d" .env > .env.tmp && echo "$1=$2$(openssl rand -hex 24)" >> .env.tmp && mv .env.tmp .env
  echo "Generated $1"
}
need SF_SIGNING_KEY ""; need SF_AUDIT_KEY ""; need SF_BOOTSTRAP_API_KEY sf_; need SF_GATEWAY_KEY sk-
need POSTGRES_PASSWORD ""; need TEMPORAL_DB_PASSWORD ""; need APP_DB_PASSWORD ""; need GRAFANA_PASSWORD ""; need SF_S3_ACCESS_KEY sf; need SF_S3_SECRET_KEY ""
