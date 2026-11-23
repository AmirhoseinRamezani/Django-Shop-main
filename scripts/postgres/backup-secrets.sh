#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
cd "$PROJECT_ROOT"

command -v gpg >/dev/null 2>&1 || {
    printf 'GnuPG (gpg) is required. No plaintext secret backup was created.\n' >&2
    exit 127
}

SECRET_FILES=(
    ".env"
    "envs/dev/django/.env"
)

for file in "${SECRET_FILES[@]}"; do
    if [[ ! -f "$file" ]]; then
        printf 'Required secret source is missing: %s\n' "$file" >&2
        exit 1
    fi
done

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUTPUT="${1:-./backups/secrets/project-secrets_${STAMP}.tar.gz.gpg}"
mkdir -p "$(dirname "$OUTPUT")"

if [[ -e "$OUTPUT" ]]; then
    printf 'Refusing to overwrite existing encrypted backup: %s\n' "$OUTPUT" >&2
    exit 1
fi

# Tar is streamed directly into GPG; no unencrypted archive is written to disk.
tar -czf - -- "${SECRET_FILES[@]}" \
    | gpg --symmetric --cipher-algo AES256 --output "$OUTPUT"

chmod 600 "$OUTPUT"
sha256sum "$OUTPUT" > "${OUTPUT}.sha256"
chmod 600 "${OUTPUT}.sha256"

printf 'Encrypted secret backup created: %s\n' "$OUTPUT"
printf 'SHA-256 manifest created: %s.sha256\n' "$OUTPUT"
printf 'The archive contains environment files. Store the GPG passphrase separately.\n'
