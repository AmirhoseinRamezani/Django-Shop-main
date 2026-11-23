#!/bin/sh
set -eu

DB_NAME="${1:-$(docker compose exec -T db printenv POSTGRES_DB | tr -d '\r\n')}"

docker compose exec -T db sh -eu -c \
  'psql --username "$POSTGRES_USER" --dbname "$1" -v ON_ERROR_STOP=1 -v app_database="$1" -f /dev/stdin' \
  sh "$DB_NAME" < "$(dirname "$0")/grant-runtime-privileges.sql"

printf 'Runtime privileges applied to %s. Verify with scripts/postgres/verify-roles.sql.\n' "$DB_NAME"
