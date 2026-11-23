#!/bin/sh
set -eu

ROLLBACK_FILE="${1:-./scripts/postgres/state/rollback_ownership.sql}"
if [ ! -s "$ROLLBACK_FILE" ]; then
  printf 'Missing ownership inventory: %s\n' "$ROLLBACK_FILE" >&2
  exit 1
fi
printf 'This will restore recorded owners for reviewed public-schema objects.\n'
printf 'Set J03_CONFIRM_OWNERSHIP_ROLLBACK=YES to continue.\n'
[ "${J03_CONFIRM_OWNERSHIP_ROLLBACK:-}" = "YES" ] || exit 2

docker compose exec -T db sh -eu -c \
  'psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -v ON_ERROR_STOP=1 -f /dev/stdin' \
  < "$ROLLBACK_FILE"
