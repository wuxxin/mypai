#!/usr/bin/env bash
set -euo pipefail

# scripts/test-pg.sh - Isolated Postgres live_db test runner for MyPAI.
# Hard-refuses any target database name that does not strictly end in '_test'.

DB_NAME="${MYPAI_TEST_PG_DB:-mypai_gateway_test}"

if [[ -z "${DB_NAME}" || "${DB_NAME}" != *_test || "${DB_NAME}" == "_test" || ! "${DB_NAME}" =~ ^[A-Za-z0-9_]+$ ]]; then
    echo "error: refusing non-test Postgres database '${DB_NAME}' (MYPAI_TEST_PG_DB must match ^[A-Za-z0-9_]+_test$)" >&2
    exit 2
fi

PYTEST_BIN="${PYTEST_BIN:-}"
if [[ $# -gt 0 ]]; then
    first_base="$(basename -- "$1")"
    if [[ "${first_base}" == pytest* ]]; then
        if [[ -z "${PYTEST_BIN}" ]]; then
            PYTEST_BIN="$1"
        fi
        shift
    fi
fi
PYTEST_BIN="${PYTEST_BIN:-pytest}"

for tool in psql createdb; do
    if ! command -v "${tool}" >/dev/null 2>&1; then
        echo "error: required PostgreSQL client tool '${tool}' not found on PATH" >&2
        exit 1
    fi
done

export PGHOST="${PGHOST:-127.0.0.1}"
export PGPORT="${PGPORT:-5432}"
export PGUSER="${PGUSER:-postgres}"

db_exists="$(psql -d postgres -Atqc "SELECT 1 FROM pg_database WHERE datname = '${DB_NAME}'")"
if [[ "${db_exists}" != "1" ]]; then
    echo "==> Creating isolated test Postgres database '${DB_NAME}'..."
    createdb -T template0 "${DB_NAME}"
fi

for ext in vector pgroonga; do
    ext_avail="$(psql -d "${DB_NAME}" -Atqc "SELECT 1 FROM pg_available_extensions WHERE name = '${ext}'")"
    if [[ "${ext_avail}" == "1" ]]; then
        psql -d "${DB_NAME}" -v ON_ERROR_STOP=1 -qc "CREATE EXTENSION IF NOT EXISTS ${ext};"
    else
        echo "note: Postgres extension '${ext}' is not available; skipping" >&2
    fi
done

export MYPAI_TEST_POSTGRES_DSN="postgresql://${PGUSER}@${PGHOST}:${PGPORT}/${DB_NAME}"
echo "==> Running live_db suite against MYPAI_TEST_POSTGRES_DSN=${MYPAI_TEST_POSTGRES_DSN}"
exec "${PYTEST_BIN}" -m live_db -v "$@"
