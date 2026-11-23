#!/bin/sh
set -eu

"$(dirname "$0")/provision-test-db.sh"
TEST_DB_NAME="$(docker compose exec -T db printenv POSTGRES_DB | tr -d '\r\n')"
TEST_DB_NAME="test_${TEST_DB_NAME}"

docker compose --profile migration run --rm \
  -e PGDB_NAME="$TEST_DB_NAME" migrate

printf '\nTest schema migrated as django_migrator. Run:\n'
printf '  docker compose exec backend pytest -q\n'
