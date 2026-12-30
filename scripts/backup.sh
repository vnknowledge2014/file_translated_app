#!/usr/bin/env bash
# Back up and restore InfiTrans persistent state.
#
#   ./scripts/backup.sh backup [dest_dir]
#   ./scripts/backup.sh restore <archive.tar.gz>
#   ./scripts/backup.sh list [dest_dir]
#
# What is captured:
#   data/db_v3  — SurrealDB surrealkv store (users, jobs, payments, glossary)
#   data/minio  — uploaded originals and translated outputs
#
# The database is stopped for the duration of a backup. surrealkv is a
# log-structured store, and copying its files while the engine is writing can
# capture a torn state that only fails at restore time — which is the worst
# moment to discover it. Downtime is a few seconds.
#
# Cron example (03:15 daily, keep 14 days):
#   15 3 * * * cd /srv/infitrans && ./scripts/backup.sh backup >> /var/log/infitrans-backup.log 2>&1

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

DEST="${2:-$ROOT/backups}"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
COMPOSE="docker compose"

die() { echo "error: $*" >&2; exit 1; }

cmd_backup() {
  mkdir -p "$DEST"
  local stamp archive
  stamp="$(date +%Y%m%d-%H%M%S)"
  archive="$DEST/infitrans-$stamp.tar.gz"

  [ -d data/db_v3 ] || die "data/db_v3 not found — run from the project root"

  echo "==> Stopping surrealdb for a consistent snapshot"
  $COMPOSE stop surrealdb >/dev/null 2>&1 || echo "    (not running — copying as-is)"

  echo "==> Archiving data/db_v3 and data/minio"
  tar -czf "$archive" data/db_v3 data/minio 2>/dev/null || {
    $COMPOSE start surrealdb >/dev/null 2>&1 || true
    die "archive failed"
  }

  echo "==> Restarting surrealdb"
  $COMPOSE start surrealdb >/dev/null 2>&1 || true

  # Verify the archive is readable before trusting it. An unverified backup is
  # a guess.
  tar -tzf "$archive" >/dev/null || die "archive is corrupt: $archive"

  echo "==> Pruning archives older than ${RETENTION_DAYS} days"
  find "$DEST" -name 'infitrans-*.tar.gz' -mtime "+${RETENTION_DAYS}" -delete 2>/dev/null || true

  echo "OK  $archive ($(du -h "$archive" | cut -f1))"
}

cmd_restore() {
  local archive="${2:-}"
  [ -n "$archive" ] || die "usage: $0 restore <archive.tar.gz>"
  [ -f "$archive" ] || die "no such archive: $archive"
  tar -tzf "$archive" >/dev/null || die "archive is corrupt: $archive"

  echo "This will REPLACE data/db_v3 and data/minio with the contents of"
  echo "  $archive"
  read -r -p "Type 'restore' to continue: " confirm
  [ "$confirm" = "restore" ] || die "aborted"

  echo "==> Stopping the stack"
  $COMPOSE down >/dev/null 2>&1 || true

  local stamp
  stamp="$(date +%Y%m%d-%H%M%S)"
  for d in data/db_v3 data/minio; do
    [ -d "$d" ] && mv "$d" "${d}.pre-restore-$stamp"
  done
  echo "    previous state kept as *.pre-restore-$stamp"

  echo "==> Extracting"
  tar -xzf "$archive"

  echo "==> Starting the stack"
  $COMPOSE up -d
  echo "OK  restored from $archive"
}

cmd_list() {
  mkdir -p "$DEST"
  ls -lh "$DEST"/infitrans-*.tar.gz 2>/dev/null || echo "no archives in $DEST"
}

case "${1:-}" in
  backup)  cmd_backup "$@" ;;
  restore) cmd_restore "$@" ;;
  list)    cmd_list "$@" ;;
  *) echo "usage: $0 {backup|restore <archive>|list} [dest_dir]" >&2; exit 2 ;;
esac
