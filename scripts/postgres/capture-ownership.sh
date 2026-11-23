#!/bin/sh
set -eu

OUTPUT="${1:-./scripts/postgres/state/rollback_ownership.sql}"
mkdir -p "$(dirname "$OUTPUT")"

docker compose exec -T db sh -eu -c \
  'psql -X -A -t --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -v ON_ERROR_STOP=1 -f /dev/stdin' \
  < "$(dirname "$0")/capture-ownership.sql" > "$OUTPUT"

printf 'Pre-upgrade ownership rollback SQL captured at %s\n' "$OUTPUT"
printf 'Review it and retain it with the backup. It is not automatically executed.\n'
