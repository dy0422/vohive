#!/usr/bin/env bash
set -Eeuo pipefail

backup_dir=${1:-}
service_name=${VOHIVE_SERVICE:-vohive}
target_binary=${VOHIVE_BINARY_PATH:-/opt/vohive/bin/vohive}

if [[ ${EUID} -ne 0 ]]; then
  echo "Run this rollback as root." >&2
  exit 1
fi
if [[ -z "$backup_dir" || ! -f "$backup_dir/vohive.original" ]]; then
  echo "Usage: $0 /opt/vohive/backups/rekey-optimized-YYYYMMDD-HHMMSS" >&2
  exit 2
fi

if [[ -f "$backup_dir/SHA256SUMS" ]]; then
  sha256sum -c "$backup_dir/SHA256SUMS"
fi

systemctl stop "$service_name"
install -o root -g root -m 0755 "$backup_dir/vohive.original" "$target_binary"
systemctl start "$service_name"

if ! systemctl is-active --quiet "$service_name"; then
  echo "VoHive failed to start after rollback." >&2
  systemctl status "$service_name" --no-pager >&2 || true
  exit 1
fi

sha256sum "$target_binary"
echo "Rollback complete."
