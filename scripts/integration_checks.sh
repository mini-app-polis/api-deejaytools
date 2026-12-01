#!/usr/bin/env bash
# The checks that need the database beyond pytest, which the canonical
# pipeline's integration stage runs after the integration suite, beside the
# same Postgres service container (integration-commands in
# .github/workflows/ci.yml). They gate like the rest.
#
#   1. migrations/001_baseline.sql is the schema drizzle builds
#      (scripts/check_baseline.sh, ADR-0009 point 2).
#   2. The web app's endpoint catalog against this change's OpenAPI
#      document, docs/openapi.json (the unit tests fail when it is stale).
#      deejaytools.com owns the check, src/contract/apiSnapshot.test.ts, and
#      keeps a copy of the document for its own pull requests; this runs the
#      check from its dev branch with this change's document in place of
#      that copy, so a change that would break the web app fails here,
#      before it merges. Both repositories are public, so it needs no
#      credentials.
#   3. The conformance suite (ADR-0010 Testing point 3, docs/CONFORMANCE.md):
#      the retired service's integration tests, in conformance/, driving
#      this service over HTTP.
#
# Needs: the synced uv environment, Node with corepack (pnpm is pinned by
# each package.json's packageManager), psql, and a local Postgres 16 as
# postgres:postgres@localhost:5432. POSTGRES_CONTAINER_ID, when set, names
# the Postgres service container: pg_dump refuses a server newer than
# itself, so the one inside that container is used.
#
# Run from the repository root:
#   bash scripts/integration_checks.sh

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PG="postgres://postgres:postgres@localhost:5432"
WORK="$(mktemp -d)"
server=""
trap '[ -z "$server" ] || kill "$server" 2>/dev/null || true; rm -rf "$WORK"' EXIT
export COREPACK_ENABLE_DOWNLOAD_PROMPT=0
corepack enable

echo "::group::Baseline matches drizzle"
if [ -n "${POSTGRES_CONTAINER_ID:-}" ]; then
  PG_DUMP="docker exec ${POSTGRES_CONTAINER_ID} pg_dump" PGURL="$PG" bash scripts/check_baseline.sh
else
  PGURL="$PG" bash scripts/check_baseline.sh
fi
echo "::endgroup::"

echo "::group::Install and type-check the conformance suite"
(cd conformance && pnpm install --frozen-lockfile && pnpm typecheck)
echo "::endgroup::"

echo "::group::The web app's schemas against this document"
git clone --quiet --depth 1 --branch dev \
  https://github.com/mini-app-polis/deejaytools-com "$WORK/deejaytools-com"
cp docs/openapi.json "$WORK/deejaytools-com/src/contract/api-deejaytools.openapi.json"
(cd "$WORK/deejaytools-com" &&
  pnpm install --frozen-lockfile &&
  pnpm exec vitest run src/contract/apiSnapshot.test.ts)
echo "::endgroup::"

echo "::group::Conformance"
psql "$PG/postgres" -v ON_ERROR_STOP=1 -q -X \
  -c "DROP DATABASE IF EXISTS conformance_test" -c "CREATE DATABASE conformance_test"
export DEEJAYTOOLS_DATABASE_URL="$PG/conformance_test"
export DEEJAYTOOLS_CLERK_JWKS_URL=http://127.0.0.1:4455/.well-known/jwks.json
export DEEJAYTOOLS_CLERK_ISSUER=https://clerk.integration.test
export TICK_SECRET=conformance-tick
export ENVIRONMENT=test
uv run uvicorn src.api_deejaytools.main:app --port 3999 > "$WORK/target.log" 2>&1 &
server=$!
for _ in $(seq 1 60); do
  curl -sf http://localhost:3999/health > /dev/null && break
  sleep 1
done
status=0
(cd conformance &&
  INTEGRATION_BASE_URL=http://localhost:3999 \
  DATABASE_URL="$DEEJAYTOOLS_DATABASE_URL" \
  INTEGRATION_EXTRA_MIGRATIONS=../migrations \
  INTEGRATION_TICK_SECRET="$TICK_SECRET" \
    pnpm test) || status=$?
if [ "$status" -ne 0 ]; then
  echo "The service's log:"
  cat "$WORK/target.log"
fi
echo "::endgroup::"
exit "$status"
