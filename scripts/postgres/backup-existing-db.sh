#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

command -v gpg >/dev/null 2>&1 || {
    printf 'GnuPG (gpg) is required. No plaintext database backup was created.\n' >&2
    exit 127
}

DB_NAME="${J03_BACKUP_DATABASE:-$(docker compose exec -T db printenv POSTGRES_DB | tr -d '\r\n')}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_FILE="${1:-./backups/${DB_NAME}_${STAMP}.dump.gpg}"
if [[ "$BACKUP_FILE" != *.gpg ]]; then
    BACKUP_FILE="${BACKUP_FILE}.gpg"
fi
BASE_NAME="${BACKUP_FILE%.dump.gpg}"
GLOBALS_FILE="${BASE_NAME}_globals.sql.gpg"
CHECKSUM_FILE="${BACKUP_FILE}.sha256"

mkdir -p "$(dirname "$BACKUP_FILE")"

for file in "$BACKUP_FILE" "$GLOBALS_FILE" "$CHECKSUM_FILE"; do
    if [[ -e "$file" ]]; then
        printf 'Refusing to overwrite existing backup: %s\n' "$file" >&2
        exit 1
    fi
done

# Database dump is encrypted as it streams; no plaintext dump is written to disk.
docker compose exec -T db sh -eu -c \
    'pg_dump --username "$POSTGRES_USER" --dbname "$1" --format=custom' \
    sh "$DB_NAME" \
    | gpg --symmetric --cipher-algo AES256 --output "$BACKUP_FILE"

# Decrypt to a pipe and validate the archive list without creating a plaintext file.
gpg --decrypt "$BACKUP_FILE" \
    | docker compose exec -T db pg_restore --list >/dev/null

# Cluster globals include role definitions and password hashes; encrypt separately.
docker compose exec -T db sh -eu -c \
    'pg_dumpall --username "$POSTGRES_USER" --globals-only' \
    | gpg --symmetric --cipher-algo AES256 --output "$GLOBALS_FILE"

chmod 600 "$BACKUP_FILE" "$GLOBALS_FILE"
sha256sum "$BACKUP_FILE" "$GLOBALS_FILE" > "$CHECKSUM_FILE"
chmod 600 "$CHECKSUM_FILE"

printf 'Encrypted database archive: %s\n' "$BACKUP_FILE"
printf 'Encrypted cluster globals (includes password hashes): %s\n' "$GLOBALS_FILE"
printf 'SHA-256 manifest: %s\n' "$CHECKSUM_FILE"
printf 'Archive listing validated. A separate restore drill is still required.\n'
