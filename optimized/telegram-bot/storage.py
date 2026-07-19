#!/usr/bin/env python3
import json
import os
import sqlite3
import threading
import time


class Storage:
    """Small SQLite store for user data, automation and audit history."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def _migrate(self):
        schema = """
        CREATE TABLE IF NOT EXISTS contacts (
          phone TEXT PRIMARY KEY,
          name TEXT NOT NULL DEFAULT '',
          note TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS rules (
          kind TEXT NOT NULL,
          value TEXT NOT NULL,
          label TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL,
          PRIMARY KEY(kind, value)
        );
        CREATE TABLE IF NOT EXISTS settings (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL,
          updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS outbound (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          message_id TEXT NOT NULL DEFAULT '',
          phone TEXT NOT NULL,
          body TEXT NOT NULL,
          device_id TEXT NOT NULL DEFAULT '',
          chat_id INTEGER NOT NULL DEFAULT 0,
          telegram_message_id INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'submitted',
          delivery_json TEXT NOT NULL DEFAULT '{}',
          attempts INTEGER NOT NULL DEFAULT 1,
          last_error TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL,
          terminal INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_outbound_pending
          ON outbound(terminal, updated_at);
        CREATE TABLE IF NOT EXISTS scheduled_sms (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          run_at INTEGER NOT NULL,
          phone TEXT NOT NULL,
          body TEXT NOT NULL,
          device_id TEXT NOT NULL DEFAULT '',
          chat_id INTEGER NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending',
          created_at INTEGER NOT NULL,
          completed_at INTEGER NOT NULL DEFAULT 0,
          error TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_scheduled_due
          ON scheduled_sms(status, run_at);
        CREATE TABLE IF NOT EXISTS digest_items (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          kind TEXT NOT NULL,
          source TEXT NOT NULL DEFAULT '',
          summary TEXT NOT NULL,
          occurred_at INTEGER NOT NULL,
          sent_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_digest_unsent
          ON digest_items(sent_at, occurred_at);
        CREATE TABLE IF NOT EXISTS call_events (
          call_id TEXT PRIMARY KEY,
          phone TEXT NOT NULL,
          occurred_at INTEGER NOT NULL,
          repeat_count INTEGER NOT NULL DEFAULT 1,
          last_seen_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_call_phone_time
          ON call_events(phone, last_seen_at);
        CREATE TABLE IF NOT EXISTS audit_log (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          occurred_at INTEGER NOT NULL,
          actor TEXT NOT NULL DEFAULT '',
          action TEXT NOT NULL,
          target TEXT NOT NULL DEFAULT '',
          result TEXT NOT NULL DEFAULT '',
          detail TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_log(occurred_at);
        """
        with self.lock, self.db:
            self.db.executescript(schema)

    def close(self):
        with self.lock:
            self.db.close()

    def execute(self, sql, args=()):
        with self.lock, self.db:
            return self.db.execute(sql, args)

    def rows(self, sql, args=()):
        with self.lock:
            return [dict(row) for row in self.db.execute(sql, args).fetchall()]

    def row(self, sql, args=()):
        with self.lock:
            value = self.db.execute(sql, args).fetchone()
            return dict(value) if value else None

    def set_contact(self, phone, name, note=""):
        now = int(time.time())
        self.execute(
            """INSERT INTO contacts(phone,name,note,created_at,updated_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(phone) DO UPDATE SET
                 name=excluded.name,note=excluded.note,updated_at=excluded.updated_at""",
            (phone, name.strip(), note.strip(), now, now),
        )

    def delete_contact(self, phone):
        self.execute("DELETE FROM contacts WHERE phone=?", (phone,))

    def contact(self, phone):
        return self.row("SELECT * FROM contacts WHERE phone=?", (phone,))

    def contact_name(self, phone):
        item = self.contact(phone)
        return item.get("name", "") if item else ""

    def contacts(self, offset=0, limit=10, search=""):
        if search:
            like = "%" + search + "%"
            return self.rows(
                """SELECT * FROM contacts WHERE phone LIKE ? OR name LIKE ? OR note LIKE ?
                   ORDER BY name,phone LIMIT ? OFFSET ?""",
                (like, like, like, limit, offset),
            )
        return self.rows(
            "SELECT * FROM contacts ORDER BY name,phone LIMIT ? OFFSET ?",
            (limit, offset),
        )

    def set_rule(self, kind, value, label=""):
        self.execute(
            """INSERT INTO rules(kind,value,label,created_at) VALUES(?,?,?,?)
               ON CONFLICT(kind,value) DO UPDATE SET label=excluded.label""",
            (kind, value, label, int(time.time())),
        )

    def delete_rule(self, kind, value):
        self.execute("DELETE FROM rules WHERE kind=? AND value=?", (kind, value))

    def has_rule(self, kind, value):
        return bool(self.row("SELECT 1 AS ok FROM rules WHERE kind=? AND value=?", (kind, value)))

    def list_rules(self, kind=""):
        if kind:
            return self.rows("SELECT * FROM rules WHERE kind=? ORDER BY created_at DESC", (kind,))
        return self.rows("SELECT * FROM rules ORDER BY kind,created_at DESC")

    def set_setting(self, key, value):
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        self.execute(
            """INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
            (key, value, int(time.time())),
        )

    def get_setting(self, key, default=""):
        item = self.row("SELECT value FROM settings WHERE key=?", (key,))
        return item["value"] if item else default

    def add_outbound(self, result, phone, body, device_id, chat_id, telegram_message_id=0):
        now = int(time.time())
        message_id = str((result or {}).get("message_id") or "")
        status = str((result or {}).get("delivery_state") or (result or {}).get("status") or "submitted")
        cur = self.execute(
            """INSERT INTO outbound(message_id,phone,body,device_id,chat_id,
               telegram_message_id,status,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (message_id, phone, body, device_id, chat_id, telegram_message_id, status, now, now),
        )
        return cur.lastrowid

    def pending_outbound(self, limit=20):
        return self.rows(
            "SELECT * FROM outbound WHERE terminal=0 ORDER BY updated_at LIMIT ?", (limit,)
        )

    def update_outbound(self, row_id, status, delivery=None, terminal=False, error=""):
        self.execute(
            """UPDATE outbound SET status=?,delivery_json=?,terminal=?,last_error=?,updated_at=?
               WHERE id=?""",
            (
                status,
                json.dumps(delivery or {}, ensure_ascii=False, separators=(",", ":")),
                1 if terminal else 0,
                error,
                int(time.time()),
                row_id,
            ),
        )

    def add_schedule(self, run_at, phone, body, device_id, chat_id):
        cur = self.execute(
            """INSERT INTO scheduled_sms(run_at,phone,body,device_id,chat_id,created_at)
               VALUES(?,?,?,?,?,?)""",
            (run_at, phone, body, device_id, chat_id, int(time.time())),
        )
        return cur.lastrowid

    def due_schedules(self, now=None, limit=10):
        return self.rows(
            "SELECT * FROM scheduled_sms WHERE status='pending' AND run_at<=? ORDER BY run_at LIMIT ?",
            (int(now or time.time()), limit),
        )

    def list_schedules(self, chat_id, limit=20):
        return self.rows(
            """SELECT * FROM scheduled_sms WHERE chat_id=? AND status='pending'
               ORDER BY run_at LIMIT ?""",
            (chat_id, limit),
        )

    def finish_schedule(self, row_id, status, error=""):
        self.execute(
            "UPDATE scheduled_sms SET status=?,error=?,completed_at=? WHERE id=?",
            (status, error, int(time.time()), row_id),
        )

    def cancel_schedule(self, row_id, chat_id):
        cur = self.execute(
            """UPDATE scheduled_sms SET status='cancelled',completed_at=?
               WHERE id=? AND chat_id=? AND status='pending'""",
            (int(time.time()), row_id, chat_id),
        )
        return cur.rowcount > 0

    def add_digest(self, kind, source, summary, occurred_at=None):
        self.execute(
            "INSERT INTO digest_items(kind,source,summary,occurred_at) VALUES(?,?,?,?)",
            (kind, source, summary[:500], int(occurred_at or time.time())),
        )

    def digest_items(self, limit=100):
        return self.rows(
            "SELECT * FROM digest_items WHERE sent_at=0 ORDER BY occurred_at LIMIT ?", (limit,)
        )

    def mark_digest_sent(self, ids):
        if not ids:
            return
        marks = ",".join("?" for _ in ids)
        self.execute(
            "UPDATE digest_items SET sent_at=? WHERE id IN (%s)" % marks,
            tuple([int(time.time())] + list(ids)),
        )

    def register_call(self, call_id, phone, occurred_at, aggregate_seconds=600):
        prior = self.row(
            """SELECT * FROM call_events WHERE phone=? AND last_seen_at>=?
               ORDER BY last_seen_at DESC LIMIT 1""",
            (phone, occurred_at - aggregate_seconds),
        )
        if prior:
            self.execute(
                "UPDATE call_events SET repeat_count=repeat_count+1,last_seen_at=? WHERE call_id=?",
                (occurred_at, prior["call_id"]),
            )
            return False, int(prior["repeat_count"]) + 1
        self.execute(
            """INSERT OR IGNORE INTO call_events(call_id,phone,occurred_at,last_seen_at)
               VALUES(?,?,?,?)""",
            (call_id, phone, occurred_at, occurred_at),
        )
        return True, 1

    def audit(self, action, target="", result="ok", detail="", actor="bot"):
        self.execute(
            """INSERT INTO audit_log(occurred_at,actor,action,target,result,detail)
               VALUES(?,?,?,?,?,?)""",
            (int(time.time()), actor, action, target, result, detail[:1000]),
        )

    def recent_audit(self, limit=20):
        return self.rows("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
