#!/usr/bin/env bash
set -Eeuo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run this installer as root." >&2
  exit 1
fi

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
install_dir=${VOHIVE_BOT_DIR:-/opt/vohive-telegram-bot}
state_dir=${VOHIVE_BOT_STATE_DIR:-/var/lib/vohive-telegram-bot}

if ! id vohivebot >/dev/null 2>&1; then
  useradd --system --home-dir "$state_dir" --create-home --shell /usr/sbin/nologin vohivebot
fi

install -d -o root -g vohivebot -m 0750 "$install_dir"
install -d -o vohivebot -g vohivebot -m 0750 "$state_dir"
install -o root -g vohivebot -m 0750 \
  "$source_dir/bot.py" "$source_dir/storage.py" "$source_dir/transcribe.py" \
  "$install_dir/"
install -o root -g root -m 0755 "$source_dir/backup.py" "$install_dir/backup.py"

if [[ ! -f "$install_dir/config.env" ]]; then
  install -o root -g vohivebot -m 0640 \
    "$source_dir/config.env.example" "$install_dir/config.env"
fi

install -o root -g root -m 0644 \
  "$source_dir/vohive-telegram-bot.service" \
  "$source_dir/vohive-telegram-backup.service" \
  "$source_dir/vohive-telegram-backup.timer" \
  /etc/systemd/system/

usermod -a -G systemd-journal vohivebot
systemctl daemon-reload

echo "Installed in $install_dir"
echo "Set secrets in $install_dir/config.env, then enable the service."
