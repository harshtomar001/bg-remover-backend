#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKUP_DIR="${1:-${SCRIPT_DIR}/../backups/postgres}"
DB_USER="${DB_USER:-postgres}"
DB_NAME="${DB_NAME:-bg_remover}"
COMPOSE_FILE="${COMPOSE_FILE:-${SCRIPT_DIR}/../docker-compose.yml}"

mkdir -p "${BACKUP_DIR}"
TIMESTAMP="$(date -u +%Y%m%d_%H%M%S)"
BACKUP_FILE="${BACKUP_DIR}/${DB_NAME}_${TIMESTAMP}.dump"

if [[ -e "${BACKUP_FILE}" ]]; then
  echo "Error: Refusing to overwrite existing backup file: ${BACKUP_FILE}" >&2
  exit 1
fi

echo "Creating PostgreSQL backup for '${DB_NAME}' -> ${BACKUP_FILE}"
if ! docker compose -f "${COMPOSE_FILE}" exec -T db pg_dump -U "${DB_USER}" -d "${DB_NAME}" -Fc > "${BACKUP_FILE}"; then
  rm -f "${BACKUP_FILE}"
  echo "Error: pg_dump failed." >&2
  exit 1
fi

if [[ ! -s "${BACKUP_FILE}" ]]; then
  rm -f "${BACKUP_FILE}"
  echo "Error: Backup file is empty." >&2
  exit 1
fi

if command -v sha256sum >/dev/null 2>&1; then
  (cd "${BACKUP_DIR}" && sha256sum "$(basename "${BACKUP_FILE}")" > "$(basename "${BACKUP_FILE}").sha256")
fi

echo "Backup completed: $(wc -c < "${BACKUP_FILE}") bytes"
