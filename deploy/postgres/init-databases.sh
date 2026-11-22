#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Runs once on first initialization of an empty Postgres data volume.
set -eu

psql -v ON_ERROR_STOP=1 -v pw="$ORTHANC_DB_PASSWORD" -U "$POSTGRES_USER" -d postgres <<'SQL'
CREATE ROLE orthanc LOGIN PASSWORD :'pw';
CREATE DATABASE orthanc OWNER orthanc;
SQL
