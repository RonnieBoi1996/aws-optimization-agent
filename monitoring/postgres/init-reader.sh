#!/bin/bash
# Runs once, when the database is first created: a login for Grafana that can only read.
set -euo pipefail
psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v pw="$GRAFANA_DB_PASSWORD" <<'SQL'
CREATE ROLE grafana_reader LOGIN PASSWORD :'pw';
GRANT CONNECT ON DATABASE optimizer TO grafana_reader;
GRANT USAGE ON SCHEMA public TO grafana_reader;
-- Tables created later by `optimizer ingest` (as the optimizer user) are readable too.
ALTER DEFAULT PRIVILEGES FOR ROLE optimizer IN SCHEMA public GRANT SELECT ON TABLES TO grafana_reader;
SQL
