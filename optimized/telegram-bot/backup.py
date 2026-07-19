#!/usr/bin/env python3
import datetime
import os
import secrets
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile


BOT_DIR = "/opt/vohive-telegram-bot"
DATA_DIR = "/var/lib/vohive-telegram-bot"
VOHIVE_DIR = "/opt/vohive"
BACKUP_DIR = "/var/backups/vohive"
KEY_PATH = "/root/.vohive-backup-passphrase"


def sqlite_copy(source, target):
    src = sqlite3.connect("file:%s?mode=ro" % source, uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def ensure_key():
    if not os.path.exists(KEY_PATH):
        with open(KEY_PATH, "w", encoding="ascii") as fh:
            fh.write(secrets.token_urlsafe(48))
        os.chmod(KEY_PATH, 0o600)


def main():
    os.makedirs(BACKUP_DIR, mode=0o700, exist_ok=True)
    ensure_key()
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    final_path = os.path.join(BACKUP_DIR, "vohive-%s.tar.gz.enc" % stamp)
    with tempfile.TemporaryDirectory(prefix="vohive-backup-") as work:
        staging = os.path.join(work, "data")
        os.makedirs(staging)
        for source, name in [
            (os.path.join(BOT_DIR, "config.env"), "bot-config.env"),
            (os.path.join(DATA_DIR, "state.json"), "bot-state.json"),
            (os.path.join(VOHIVE_DIR, "config", "config.yaml"), "vohive-config.yaml"),
        ]:
            if os.path.exists(source):
                shutil.copy2(source, os.path.join(staging, name))
        for source, name in [
            (os.path.join(DATA_DIR, "bot.db"), "bot.db"),
            (os.path.join(VOHIVE_DIR, "data", "vohive.db"), "vohive.db"),
        ]:
            if os.path.exists(source):
                sqlite_copy(source, os.path.join(staging, name))
        archive = os.path.join(work, "backup.tar.gz")
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(staging, arcname="vohive-backup")
        subprocess.check_call([
            "openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt",
            "-in", archive, "-out", final_path, "-pass", "file:" + KEY_PATH,
        ])
        os.chmod(final_path, 0o600)
    cutoff = datetime.datetime.now() - datetime.timedelta(days=14)
    for name in os.listdir(BACKUP_DIR):
        path = os.path.join(BACKUP_DIR, name)
        if name.endswith(".enc") and datetime.datetime.fromtimestamp(os.path.getmtime(path)) < cutoff:
            os.remove(path)
    print(final_path)


if __name__ == "__main__":
    main()
