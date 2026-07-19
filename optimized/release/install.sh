#!/usr/bin/env bash
set -Eeuo pipefail

readonly EXPECTED_SHA256="7be89c0a4f85b204913aa65747214c15e9119fc5f3645f042b5abda02acb0a7a"

if [[ ${EUID} -ne 0 ]]; then
  echo "Run this installer as root." >&2
  exit 1
fi

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source_binary="$package_dir/vohive"
service_name=${VOHIVE_SERVICE:-vohive}
target_binary=${VOHIVE_BINARY_PATH:-/opt/vohive/bin/vohive}
backup_root=${VOHIVE_BACKUP_ROOT:-/opt/vohive/backups}

if [[ ! -x "$source_binary" ]]; then
  echo "Package is incomplete: $source_binary is missing or not executable." >&2
  exit 1
fi
if [[ ! -f "$target_binary" ]]; then
  echo "Existing VoHive installation not found at $target_binary." >&2
  exit 1
fi

actual_sha256=$(sha256sum "$source_binary" | awk '{print $1}')
if [[ "$actual_sha256" != "$EXPECTED_SHA256" ]]; then
  echo "Binary checksum mismatch." >&2
  exit 1
fi

timestamp=$(date +%Y%m%d-%H%M%S)
backup_dir="$backup_root/rekey-optimized-$timestamp"
install -d -o root -g root -m 0700 "$backup_dir"
install -o root -g root -m 0755 "$target_binary" "$backup_dir/vohive.original"
install -o root -g root -m 0700 "$package_dir/rollback.sh" "$backup_dir/rollback.sh"

if [[ -f /opt/vohive/config/config.yaml ]]; then
  install -o root -g root -m 0600 \
    /opt/vohive/config/config.yaml "$backup_dir/config.yaml"
fi
if [[ -f /etc/systemd/system/vohive.service ]]; then
  install -o root -g root -m 0600 \
    /etc/systemd/system/vohive.service "$backup_dir/vohive.service"
fi
sha256sum "$backup_dir/vohive.original" > "$backup_dir/SHA256SUMS"

install -o root -g root -m 0755 "$source_binary" "$target_binary.new"
mv -f "$target_binary.new" "$target_binary"
systemctl restart "$service_name"
sleep 3

if ! systemctl is-active --quiet "$service_name"; then
  echo "VoHive failed to start; rolling back automatically." >&2
  "$backup_dir/rollback.sh" "$backup_dir"
  exit 1
fi

echo "VoHive Rekey optimization installed successfully."
echo "Backup: $backup_dir"
echo "Rollback: $backup_dir/rollback.sh $backup_dir"
