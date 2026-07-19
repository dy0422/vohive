# VoHive Telegram Bot V2.2

Telegram front end for VoHive SMS, incoming-call notifications and Visual Voicemail.

## Features

- Chinese command menu and inline navigation
- Named contacts, conversation history and one-tap replies
- SMS delivery tracking and retry visibility
- Device health monitoring and rate-limited VoWiFi auto-reconnect
- Local voicemail transcription with whisper.cpp
- OTP extraction, message categories, quiet hours and notification rules
- Aggregated incoming-call alerts
- Scheduled SMS and daily digest
- Multi-device selection, USSD and confirmed eSIM operations
- SQLite audit trail and daily encrypted backups

## Safety

Only Telegram users or chats in the allowlist are accepted. USSD, VoWiFi reconnect and
eSIM mutations require a short-lived confirmation. The service runs as the unprivileged
`vohivebot` user; the backup job runs separately as root.

## Commands

Use `/menu` for the normal interface and `/help` for the complete command list. All
displayed times are Asia/Shanghai (UTC+8).

## Installation

Run as root on the Debian host that runs VoHive:

```bash
./install.sh
```

Then edit `/opt/vohive-telegram-bot/config.env`. At minimum, set the Telegram
Bot token, the allowed chat/user IDs, and the current VoHive web password.
The installer intentionally never creates these secrets for you.

```bash
systemctl enable --now vohive-telegram-bot
systemctl status vohive-telegram-bot --no-pager
```

All displayed times use Asia/Shanghai (UTC+8). The example configuration does
not contain a real token, chat ID, SIM identity, phone number, or device ID.
