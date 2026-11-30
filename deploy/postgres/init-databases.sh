#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
set -eu

ensure_database() {
    DB_PASSWORD="$2" psql -X -v ON_ERROR_STOP=1 -v db="$1" -U "$POSTGRES_USER" -d postgres <<'SQL'
\getenv pw DB_PASSWORD
SELECT pg_advisory_lock(8100, 1);
SELECT format('CREATE ROLE %I LOGIN', :'db')
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'db')\gexec
SELECT format('ALTER ROLE %I LOGIN PASSWORD %L', :'db', :'pw')\gexec
SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'db')
 WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db')\gexec
SQL
}
ensure_database orthanc "$ORTHANC_DB_PASSWORD"
if [ -n "${HILUM_DB_PASSWORD:-}" ]; then
    ensure_database hilum "$HILUM_DB_PASSWORD"
fi
