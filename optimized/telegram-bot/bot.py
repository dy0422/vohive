#!/usr/bin/env python3
import email
import email.policy
import imaplib
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone, timedelta

from storage import Storage
from transcribe import LocalTranscriber


CN_TZ = timezone(timedelta(hours=8))


def now_cn():
    return datetime.now(CN_TZ)


def classify_sms(text):
    value = str(text or "")
    lower = value.lower()
    otp = ""
    otp_context = re.search(
        r"(?:code|otp|pin|验证码|校验码|动态码|verification)[^0-9]{0,24}([0-9]{4,8})",
        value,
        re.I,
    )
    if otp_context:
        otp = otp_context.group(1)
    categories = [
        ("验证码", ["verification", "验证码", "otp", "security code", "one-time"]),
        ("账单", ["payment", "账单", "invoice", "bill", "due", "余额"]),
        ("快递", ["delivery", "delivered", "package", "快递", "包裹", "取件"]),
        ("银行", ["bank", "银行", "transaction", "purchase", "card ending"]),
    ]
    category = "普通"
    for name, words in categories:
        if any(word in lower for word in words):
            category = name
            break
    return {"category": category, "otp": otp}


def parse_hhmm(value):
    match = re.match(r"^(\d{1,2}):(\d{2})$", str(value or "").strip())
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour * 60 + minute


def in_quiet_hours(start, end, current=None):
    start_min = parse_hhmm(start)
    end_min = parse_hhmm(end)
    if start_min is None or end_min is None or start_min == end_min:
        return False
    current = current or now_cn()
    minute = current.hour * 60 + current.minute
    if start_min < end_min:
        return start_min <= minute < end_min
    return minute >= start_min or minute < end_min


def env(name, default=""):
    return os.environ.get(name, default).strip()


def env_int(name, default):
    value = env(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def env_bool(name, default=False):
    value = env(name)
    if not value:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def split_ids(value):
    ids = set()
    for part in (value or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            pass
    return ids


def mask_phone(phone):
    value = str(phone or "")
    digits = re.sub(r"\D+", "", value)
    if len(digits) <= 4:
        return value
    return value.replace(digits[-4:], "****")


def parse_sms_command(text):
    match = re.match(r"^/(send|reply)(?:@\w+)?\s+(.+)$", text, re.S)
    if not match:
        return None
    rest = match.group(2).strip()
    if not rest:
        return None

    spaced = re.match(r"^(\+?[\d][\d\s().-]{5,24}\d)\s+(.+)$", rest, re.S)
    if spaced:
        return spaced.group(1).strip(), spaced.group(2).strip()

    compact = re.match(r"^(\+?\d{7,15})(.+)$", rest, re.S)
    if compact:
        return compact.group(1).strip(), compact.group(2).strip()

    return None


def parse_mbox_update(content):
    text = str(content or "")
    if "MBOXUPDATE?" not in text:
        return None
    pairs = dict(re.findall(r"([A-Za-z0-9_]+)=([^;]+)", text))
    if not pairs.get("server") or not pairs.get("pw"):
        return None
    return {
        "username": pairs.get("name") or pairs.get("user") or "",
        "server": pairs.get("server") or "",
        "port": int(pairs.get("port") or "993"),
        "password": pairs.get("pw") or "",
    }


def safe_filename(name, fallback):
    value = os.path.basename(str(name or "").strip())
    value = re.sub(r"[^A-Za-z0-9._ -]+", "_", value).strip(" .")
    return value or fallback


def format_cn_time(value):
    text = str(value or "").strip()
    if not text:
        return "-"
    try:
        if re.match(r"^\d{4}-\d{2}-\d{2}T", text):
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        else:
            dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone(timedelta(hours=8)))
        weekdays = "一二三四五六日"
        return (
            f"{dt.year}年{dt.month:02d}月{dt.day:02d}日 "
            f"周{weekdays[dt.weekday()]} {dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"
        )
    except Exception:
        return text


def voicemail_caller(value):
    text = str(value or "")
    match = re.search(r"VOICE=(\+?\d{7,15})", text, re.I)
    if match:
        return match.group(1)
    match = re.search(r"(\+?\d{7,15})", text)
    if match:
        return match.group(1)
    return text or "-"


def http_json(method, url, payload=None, headers=None, timeout=30):
    headers = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            if not text:
                return resp.status, None
            try:
                return resp.status, json.loads(text)
            except json.JSONDecodeError:
                return resp.status, {"raw": text}
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            body = {"raw": text}
        return exc.code, body


class State:
    def __init__(self, path):
        self.path = path
        self.data = {"telegram_offset": 0, "sms_seen": {}}
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except FileNotFoundError:
            pass
        except Exception as exc:
            print(f"failed to load state: {exc}", file=sys.stderr, flush=True)

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, self.path)


class Telegram:
    def __init__(self, token, api_base):
        self.token = token
        self.api_base = api_base.rstrip("/")

    def call(self, method, payload=None, timeout=35):
        url = f"{self.api_base}/bot{self.token}/{method}"
        status, body = http_json("POST", url, payload or {}, timeout=timeout)
        if status >= 400 or not isinstance(body, dict) or body.get("ok") is False:
            raise RuntimeError(f"telegram {method} failed: HTTP {status} {body}")
        return body.get("result")

    def get_updates(self, offset, timeout_seconds=25):
        payload = {
            "offset": offset,
            "timeout": timeout_seconds,
            "allowed_updates": ["message", "callback_query"],
        }
        return self.call("getUpdates", payload, timeout=timeout_seconds + 10) or []

    def answer_callback_query(self, callback_query_id, text=""):
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        return self.call("answerCallbackQuery", payload, timeout=20)

    def set_commands(self, commands):
        return self.call(
            "setMyCommands",
            {"commands": [{"command": command, "description": description} for command, description in commands]},
            timeout=20,
        )

    def send_message(self, chat_id, text, reply_markup=None, reply_to_message_id=None):
        chunks = []
        while text:
            chunks.append(text[:3900])
            text = text[3900:]
        chunks = chunks or [""]
        result = None
        for idx, chunk in enumerate(chunks):
            payload = {
                "chat_id": chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if idx == len(chunks) - 1 and reply_markup:
                payload["reply_markup"] = reply_markup
            if reply_to_message_id:
                payload["reply_to_message_id"] = reply_to_message_id
            result = self.call(
                "sendMessage",
                payload,
                timeout=20,
            )
        return result

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:3900],
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageText", payload, timeout=20)

    def send_document(self, chat_id, filename, content, caption=""):
        boundary = "----vohive-telegram-" + uuid.uuid4().hex
        fields = {
            "chat_id": str(chat_id),
            "caption": caption[:1024],
        }
        parts = []
        for name, value in fields.items():
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="document"; filename="{filename}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n"
            ).encode("utf-8")
        )
        parts.append(content)
        parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)
        url = f"{self.api_base}/bot{self.token}/sendDocument"
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not data.get("ok"):
            raise RuntimeError(f"telegram sendDocument failed: {data}")
        return data.get("result")


class VoHive:
    def __init__(self, base_url, username, password):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.token = ""
        self.token_obtained_at = 0

    def login(self):
        status, body = http_json(
            "POST",
            f"{self.base_url}/auth/login",
            {"username": self.username, "password": self.password},
            timeout=20,
        )
        if status != 200 or not isinstance(body, dict) or not body.get("token"):
            raise RuntimeError(f"VoHive login failed: HTTP {status} {body}")
        self.token = str(body["token"])
        self.token_obtained_at = time.time()

    def request(self, method, path, payload=None, params=None, retry=True):
        if not self.token or time.time() - self.token_obtained_at > 12 * 3600:
            self.login()
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        status, body = http_json(
            method,
            url,
            payload,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=45,
        )
        if status == 401 and retry:
            self.login()
            return self.request(method, path, payload, params, retry=False)
        if status >= 400:
            raise RuntimeError(f"VoHive {method} {path} failed: HTTP {status} {body}")
        return body

    def devices(self):
        body = self.request("GET", "/devices")
        return body.get("devices", []) if isinstance(body, dict) else []

    def sms_contacts(self, device_id=""):
        params = {"limit": "200"}
        if device_id:
            params["device_id"] = device_id
        body = self.request("GET", "/sms/contacts", params=params)
        return body if isinstance(body, list) else []

    def sms_thread(self, peer, device_id="", imsi="", limit=20):
        params = {"peer": peer, "limit": str(limit)}
        if device_id:
            params["device_id"] = device_id
        if imsi:
            params["imsi"] = imsi
        body = self.request("GET", "/sms/thread", params=params)
        return body if isinstance(body, list) else []

    def latest_voicemail_config(self, device_id="", imsi=""):
        messages = self.sms_thread("128", device_id=device_id, imsi=imsi, limit=30)
        for msg in messages:
            config = parse_mbox_update(msg.get("content") or "")
            if config:
                return config
        return None

    def send_sms(self, phone, message, device_id="", imsi=""):
        payload = {"phone": phone, "message": message}
        if device_id:
            payload["device_id"] = device_id
        if imsi:
            payload["imsi"] = imsi
        return self.request("POST", "/sms/send", payload=payload)

    def sms_delivery(self, message_id):
        return self.request("GET", "/sms/delivery/" + urllib.parse.quote(str(message_id), safe=""))

    def device_status(self, device_id):
        return self.request("GET", "/devices/%s/status" % urllib.parse.quote(device_id, safe=""))

    def reconnect_vowifi(self, device_id):
        return self.request("POST", "/devices/%s/vowifi/actions/reconnect" % urllib.parse.quote(device_id, safe=""))

    def execute_ussd(self, device_id, command):
        return self.request(
            "POST",
            "/devices/%s/actions/ussd" % urllib.parse.quote(device_id, safe=""),
            payload={"command": command, "timeout_ms": 45000},
        )

    def esim_profiles(self, device_id):
        body = self.request("GET", "/devices/%s/esim/profiles" % urllib.parse.quote(device_id, safe=""))
        return body if isinstance(body, list) else []

    def esim_eids(self, device_id):
        return self.request("GET", "/devices/%s/esim/eids" % urllib.parse.quote(device_id, safe=""))

    def esim_switch(self, device_id, iccid, aid_hex=""):
        payload = {"iccid": iccid}
        if aid_hex:
            payload["aid_hex"] = aid_hex
        return self.request(
            "POST",
            "/devices/%s/esim/actions/switch" % urllib.parse.quote(device_id, safe=""),
            payload=payload,
        )

    def esim_delete(self, device_id, iccid, aid_hex=""):
        params = {"aid_hex": aid_hex} if aid_hex else None
        return self.request(
            "DELETE",
            "/devices/%s/esim/profiles/%s" % (
                urllib.parse.quote(device_id, safe=""),
                urllib.parse.quote(iccid, safe=""),
            ),
            params=params,
        )

    def esim_download(self, device_id, smdp, matching_id="", confirmation_code=""):
        params = {"smdp": smdp}
        if matching_id:
            params["matching_id"] = matching_id
        if confirmation_code:
            params["confirmation_code"] = confirmation_code
        return self.request(
            "GET",
            "/devices/%s/esim/actions/download" % urllib.parse.quote(device_id, safe=""),
            params=params,
        )


class Bot:
    def __init__(self):
        token = env("TELEGRAM_BOT_TOKEN")
        if not token:
            raise SystemExit("TELEGRAM_BOT_TOKEN is empty")
        self.telegram = Telegram(token, env("TELEGRAM_API_BASE", "https://api.telegram.org"))
        self.vohive = VoHive(
            env("VOHIVE_BASE_URL", "http://127.0.0.1:7575/api"),
            env("VOHIVE_USERNAME", "admin"),
            env("VOHIVE_PASSWORD", "admin"),
        )
        self.default_device_id = env("VOHIVE_DEVICE_ID")
        self.allowed_chat_ids = split_ids(env("TELEGRAM_ALLOWED_CHAT_IDS"))
        self.allowed_user_ids = split_ids(env("TELEGRAM_ALLOWED_USER_IDS"))
        self.sms_poll_seconds = env_int("SMS_POLL_SECONDS", 15)
        self.call_poll_seconds = env_int("CALL_POLL_SECONDS", 5)
        self.default_country_code = re.sub(r"\D+", "", env("DEFAULT_COUNTRY_CODE", "1"))
        self.forward_existing = env_bool("FORWARD_EXISTING_ON_START", False)
        self.state = State(env("STATE_PATH", "/var/lib/vohive-telegram-bot/state.json"))
        self.storage = Storage(env("DB_PATH", "/var/lib/vohive-telegram-bot/bot.db"))
        self.transcriber = LocalTranscriber(
            ffmpeg=env("FFMPEG_PATH", "/usr/bin/ffmpeg"),
            whisper_cli=env("WHISPER_CLI", "/opt/whisper.cpp/main"),
            model=env("WHISPER_MODEL", "/opt/whisper.cpp/models/ggml-tiny.bin"),
            language=env("WHISPER_LANGUAGE", "auto"),
            threads=env_int("WHISPER_THREADS", 2),
        )
        self.health_poll_seconds = env_int("HEALTH_POLL_SECONDS", 30)
        self.health_alert_grace_seconds = env_int("HEALTH_ALERT_GRACE_SECONDS", 300)
        self.auto_reconnect_grace_seconds = env_int("AUTO_RECONNECT_GRACE_SECONDS", 300)
        self.auto_reconnect_cooldown_seconds = env_int("AUTO_RECONNECT_COOLDOWN_SECONDS", 1800)
        self.delivery_poll_seconds = env_int("DELIVERY_POLL_SECONDS", 20)
        self.automation_poll_seconds = env_int("AUTOMATION_POLL_SECONDS", 10)
        self.next_sms_poll = 0
        self.next_call_poll = 0
        self.next_health_poll = 0
        self.next_delivery_poll = 0
        self.next_automation_poll = 0

    def is_allowed(self, chat_id, user_id):
        if self.allowed_chat_ids and chat_id in self.allowed_chat_ids:
            return True
        if self.allowed_user_ids and user_id in self.allowed_user_ids:
            return True
        return False

    def admin_chat_ids(self):
        return sorted(self.allowed_chat_ids)

    def send_admins(self, text, reply_markup=None):
        for chat_id in self.admin_chat_ids():
            try:
                self.telegram.send_message(chat_id, text, reply_markup=reply_markup)
            except Exception:
                traceback.print_exc()

    def security_alert(self, key, text, cooldown=900):
        alerts = self.state.data.setdefault("security_alerts", {})
        now = int(time.time())
        if now - int(alerts.get(key) or 0) < cooldown:
            return
        alerts[key] = now
        self.state.save()
        self.send_admins("安全提醒\n\n" + text)
        self.storage.audit("security_alert", key, "alerted", text[:500])

    def choose_device(self, chat_id=0):
        selected = self.storage.get_setting("default_device:%s" % chat_id, "") if chat_id else ""
        if selected:
            return selected
        if self.default_device_id:
            return self.default_device_id
        devices = [d for d in self.vohive.devices() if d.get("running")]
        if not devices:
            return ""
        return str(devices[0].get("id") or "")

    def contact_label(self, phone):
        phone = self.normalize_phone(phone)
        name = self.storage.contact_name(phone)
        return "%s（%s）" % (name, phone) if name else phone

    def main_menu(self):
        return {
            "inline_keyboard": [
                [
                    {"text": "最近短信", "callback_data": "menu|contacts|0"},
                    {"text": "发送短信", "callback_data": "menu|send"},
                ],
                [
                    {"text": "语音留言", "callback_data": "menu|voicemail"},
                    {"text": "设备状态", "callback_data": "menu|status"},
                ],
                [
                    {"text": "定时任务", "callback_data": "menu|tasks"},
                    {"text": "更多功能", "callback_data": "menu|more"},
                ],
            ]
        }

    def show_menu(self, chat_id, edit_message_id=0):
        text = "电话助手\n\n请选择要使用的功能。"
        if edit_message_id:
            return self.telegram.edit_message(chat_id, edit_message_id, text, self.main_menu())
        return self.telegram.send_message(chat_id, text, reply_markup=self.main_menu())

    def device_imsi(self):
        for item in self.vohive.sms_contacts(self.default_device_id):
            imsi = str(item.get("imsi") or "")
            if imsi:
                return imsi
        return ""

    def normalize_phone(self, phone):
        raw = str(phone or "").strip()
        if not raw:
            return raw
        compact = re.sub(r"[\s().-]+", "", raw)
        if compact.startswith("+"):
            return "+" + re.sub(r"\D+", "", compact)
        if compact.startswith("00"):
            return "+" + re.sub(r"\D+", "", compact[2:])
        digits = re.sub(r"\D+", "", compact)
        if self.default_country_code == "1" and len(digits) == 10:
            return "+1" + digits
        if self.default_country_code == "1" and len(digits) == 11 and digits.startswith("1"):
            return "+" + digits
        if self.default_country_code and digits and not raw.startswith("+"):
            return "+" + self.default_country_code + digits
        return raw

    def reply_button(self, phone):
        target = self.normalize_phone(phone)
        data = f"reply|{target}"
        if len(data.encode("utf-8")) > 64:
            return None
        return {"inline_keyboard": [[{"text": "回复", "callback_data": data}]]}

    def pending_reply_key(self, chat_id, user_id):
        return f"{chat_id}:{user_id}"

    def set_pending_reply(self, chat_id, user_id, phone):
        pending = self.state.data.setdefault("pending_replies", {})
        pending[self.pending_reply_key(chat_id, user_id)] = {
            "phone": self.normalize_phone(phone),
            "created_at": int(time.time()),
        }
        self.state.save()

    def pop_pending_reply(self, chat_id, user_id):
        pending = self.state.data.setdefault("pending_replies", {})
        item = pending.pop(self.pending_reply_key(chat_id, user_id), None)
        if item is not None:
            self.state.save()
        return item or {}

    def clear_pending_reply(self, chat_id, user_id):
        return bool(self.pop_pending_reply(chat_id, user_id))

    def pending_reply_markup(self):
        return {"inline_keyboard": [[{"text": "取消回复", "callback_data": "cancel_reply"}]]}

    def set_pending_action(self, chat_id, user_id, action, data=None):
        pending = self.state.data.setdefault("pending_actions", {})
        pending[self.pending_reply_key(chat_id, user_id)] = {
            "action": action,
            "data": data or {},
            "created_at": int(time.time()),
        }
        self.state.save()

    def pop_pending_action(self, chat_id, user_id):
        pending = self.state.data.setdefault("pending_actions", {})
        item = pending.pop(self.pending_reply_key(chat_id, user_id), None)
        if item is not None:
            self.state.save()
        return item or {}

    def create_confirmation(self, action, data, chat_id, user_id):
        nonce = uuid.uuid4().hex[:10]
        confirmations = self.state.data.setdefault("confirmations", {})
        confirmations[nonce] = {
            "action": action,
            "data": data,
            "chat_id": chat_id,
            "user_id": user_id,
            "expires_at": int(time.time()) + 300,
        }
        self.state.save()
        return nonce

    def take_confirmation(self, nonce, chat_id, user_id):
        confirmations = self.state.data.setdefault("confirmations", {})
        item = confirmations.pop(nonce, None)
        self.state.save()
        if not item:
            return {}
        if item.get("chat_id") != chat_id or item.get("user_id") != user_id:
            return {}
        if int(item.get("expires_at") or 0) < int(time.time()):
            return {}
        return item

    def confirmation_markup(self, nonce):
        return {
            "inline_keyboard": [[
                {"text": "确认执行", "callback_data": "confirm|" + nonce},
                {"text": "取消", "callback_data": "confirm_cancel|" + nonce},
            ]]
        }

    def send_sms_reply(self, chat_id, raw_phone, body):
        phone = self.normalize_phone(raw_phone)
        device_id = self.choose_device(chat_id)
        if not device_id:
            self.telegram.send_message(chat_id, "没有可用设备，短信未发送。")
            return
        if self.storage.has_rule("blocked", phone):
            self.telegram.send_message(chat_id, "该号码在黑名单中。请先使用 /unblock 解除后再发送。")
            return
        print(f"sending sms device={device_id} phone={mask_phone(phone)} chars={len(body)}", flush=True)
        try:
            result = self.vohive.send_sms(phone, body, device_id=device_id)
        except Exception as exc:
            self.storage.audit("sms_send", phone, "failed", str(exc), str(chat_id))
            raise
        parts = result.get("parts_total") if isinstance(result, dict) else None
        message_id = str(result.get("message_id") or "") if isinstance(result, dict) else ""
        delivery_state = str(result.get("delivery_state") or result.get("status") or "已提交")
        note = ""
        if raw_phone != phone:
            note = f"\n号码已规范化：{raw_phone} -> {phone}"
        sent = self.telegram.send_message(
            chat_id,
            f"短信状态：{delivery_state}\n收件人：{self.contact_label(phone)}\n段数：{parts or '-'}"
            f"{note}\n\n正在跟踪运营商投递状态。",
        )
        telegram_message_id = int((sent or {}).get("message_id") or 0)
        self.storage.add_outbound(
            result if isinstance(result, dict) else {}, phone, body, device_id,
            chat_id, telegram_message_id,
        )
        self.storage.audit("sms_send", phone, "submitted", "message_id=" + message_id, str(chat_id))
        return result

    def show_contacts(self, chat_id, offset=0, edit_message_id=0):
        contacts = self.vohive.sms_contacts(self.choose_device(chat_id))
        page = contacts[offset:offset + 8]
        if not page:
            text = "最近短信\n\n暂无联系人。"
            markup = {"inline_keyboard": [[{"text": "返回", "callback_data": "menu|home"}]]}
        else:
            rows = []
            for item in page:
                phone = self.normalize_phone(item.get("peer") or "")
                label = self.contact_label(phone)
                preview = str(item.get("last_content") or "").replace("\n", " ")[:28]
                text_label = (label + (" · " + preview if preview else ""))[:54]
                rows.append([{"text": text_label, "callback_data": "thread|" + phone + "|0"}])
            nav = []
            if offset > 0:
                nav.append({"text": "上一页", "callback_data": "menu|contacts|%s" % max(0, offset - 8)})
            if len(contacts) > offset + 8:
                nav.append({"text": "下一页", "callback_data": "menu|contacts|%s" % (offset + 8)})
            if nav:
                rows.append(nav)
            rows.append([{"text": "返回", "callback_data": "menu|home"}])
            text = "最近短信\n\n点击联系人查看会话。"
            markup = {"inline_keyboard": rows}
        if edit_message_id:
            return self.telegram.edit_message(chat_id, edit_message_id, text, markup)
        return self.telegram.send_message(chat_id, text, reply_markup=markup)

    def show_thread(self, chat_id, phone, offset=0, edit_message_id=0):
        phone = self.normalize_phone(phone)
        messages = self.vohive.sms_thread(phone, device_id=self.choose_device(chat_id), limit=50)
        total = len(messages)
        end = max(0, total - offset)
        start = max(0, end - 8)
        page = messages[start:end]
        lines = ["会话：%s" % self.contact_label(phone), ""]
        for msg in page:
            direction = "收" if int(msg.get("type") or 0) == 1 else "发"
            lines.append("[%s] %s\n%s" % (
                direction,
                format_cn_time(msg.get("timestamp")),
                str(msg.get("content") or "")[:500],
            ))
        if not page:
            lines.append("暂无短信。")
        rows = [[
            {"text": "回复", "callback_data": "reply|" + phone},
            {"text": "设置姓名", "callback_data": "contact_set|" + phone},
        ]]
        if start > 0:
            rows.append([{"text": "更早记录", "callback_data": "thread|%s|%s" % (phone, offset + 8)}])
        rows.append([{"text": "返回", "callback_data": "menu|contacts|0"}])
        markup = {"inline_keyboard": rows}
        text = "\n\n".join(lines)
        if edit_message_id:
            return self.telegram.edit_message(chat_id, edit_message_id, text, markup)
        return self.telegram.send_message(chat_id, text, reply_markup=markup)

    def format_device(self, dev):
        modem = dev.get("modem") or {}
        runtime = dev.get("vowifi_runtime") or {}
        signal = modem.get("signal_dbm")
        if signal is None:
            signal = dev.get("signal_dbm")
        return (
            "设备：%s\n状态：%s\n短信：%s\nVoWiFi：%s\n信号：%s dBm\n网络：%s"
            % (
                dev.get("name") or dev.get("id") or "-",
                "正常" if dev.get("running") and dev.get("healthy") else "异常",
                "可用" if dev.get("sms_enabled") else "不可用",
                "在线" if runtime.get("sms_ready") or runtime.get("ims_ready") or dev.get("vowifi_active") else (
                    "连接中" if dev.get("vowifi_enabled") else "关闭"
                ),
                signal if signal is not None else "-",
                "隧道正常" if runtime.get("tunnel_ready") else (
                    "蜂窝已连接" if dev.get("network_connected") else "未连接"
                ),
            )
        )

    def show_status(self, chat_id, edit_message_id=0):
        devices = self.vohive.devices()
        if not devices:
            text = "没有找到 VoHive 设备。"
            markup = {"inline_keyboard": [[{"text": "返回", "callback_data": "menu|home"}]]}
        else:
            text = "\n\n".join(self.format_device(dev) for dev in devices)
            rows = []
            for dev in devices:
                device_id = str(dev.get("id") or "")
                rows.append([
                    {"text": "选择 " + str(dev.get("name") or device_id), "callback_data": "device_select|" + device_id},
                    {"text": "重连", "callback_data": "reconnect|" + device_id},
                ])
            rows.append([{"text": "返回", "callback_data": "menu|home"}])
            markup = {"inline_keyboard": rows}
        if edit_message_id:
            return self.telegram.edit_message(chat_id, edit_message_id, text, markup)
        return self.telegram.send_message(chat_id, text, reply_markup=markup)

    def show_tasks(self, chat_id, edit_message_id=0):
        tasks = self.storage.list_schedules(chat_id)
        lines = ["定时短信"]
        rows = []
        for item in tasks:
            dt = datetime.fromtimestamp(int(item["run_at"]), CN_TZ)
            lines.append("#%s  %s\n%s：%s" % (
                item["id"], dt.strftime("%m月%d日 %H:%M"),
                self.contact_label(item["phone"]), str(item["body"])[:50],
            ))
            rows.append([{"text": "取消 #%s" % item["id"], "callback_data": "task_cancel|%s" % item["id"]}])
        if not tasks:
            lines.append("\n当前没有待执行任务。")
        lines.append("\n新建格式：/schedule 2026-07-12 09:30 号码 内容")
        rows.append([{"text": "返回", "callback_data": "menu|home"}])
        markup = {"inline_keyboard": rows}
        text = "\n\n".join(lines)
        if edit_message_id:
            return self.telegram.edit_message(chat_id, edit_message_id, text, markup)
        return self.telegram.send_message(chat_id, text, reply_markup=markup)

    def show_more(self, chat_id, edit_message_id=0):
        text = (
            "更多功能\n\n"
            "联系人：/contact 号码 姓名\n"
            "查询 USSD：/ussd 指令\n"
            "eSIM：/esim\n"
            "安静时段：/quiet 22:00 08:00\n"
            "每日摘要：/digest 09:00\n"
            "黑名单：/block 号码\n"
            "重要联系人：/important 号码\n"
            "操作记录：/audit"
        )
        markup = {"inline_keyboard": [[
            {"text": "eSIM", "callback_data": "esim|" + self.choose_device(chat_id)},
            {"text": "规则列表", "callback_data": "rules|list"},
        ], [{"text": "返回", "callback_data": "menu|home"}]]}
        if edit_message_id:
            return self.telegram.edit_message(chat_id, edit_message_id, text, markup)
        return self.telegram.send_message(chat_id, text, reply_markup=markup)

    def show_esim(self, chat_id, device_id, edit_message_id=0):
        profiles = self.vohive.esim_profiles(device_id)
        lines = ["eSIM Profiles", "设备：" + device_id]
        rows = []
        for profile in profiles:
            iccid = str(profile.get("iccid") or "")
            name = str(profile.get("name") or profile.get("service_provider_name") or "未命名")
            lines.append("%s\nICCID：%s\n状态：%s" % (name, iccid, profile.get("state_text") or "-"))
            rows.append([{"text": "切换到 " + name[:24], "callback_data": "esim_switch|%s|%s" % (device_id, iccid)}])
        if not profiles:
            lines.append("\n没有读取到 eSIM Profile，设备可能使用实体 SIM。")
        rows.append([{"text": "返回", "callback_data": "menu|more"}])
        markup = {"inline_keyboard": rows}
        text = "\n\n".join(lines)
        if edit_message_id:
            return self.telegram.edit_message(chat_id, edit_message_id, text, markup)
        return self.telegram.send_message(chat_id, text, reply_markup=markup)

    def execute_confirmation(self, item, chat_id):
        action = item.get("action")
        data = item.get("data") or {}
        device_id = str(data.get("device_id") or self.choose_device(chat_id))
        try:
            if action == "reconnect":
                self.vohive.reconnect_vowifi(device_id)
                text = "已发送 VoWiFi 重连指令。"
            elif action == "ussd":
                result = self.vohive.execute_ussd(device_id, str(data.get("command") or ""))
                text = "USSD 返回\n\n" + str((result or {}).get("result") or (result or {}).get("status") or result)
            elif action == "esim_switch":
                self.vohive.esim_switch(device_id, str(data.get("iccid") or ""))
                text = "eSIM 切换指令已执行，请稍后查看设备状态。"
            elif action == "esim_delete":
                self.vohive.esim_delete(device_id, str(data.get("iccid") or ""))
                text = "eSIM Profile 已删除。"
            elif action == "esim_download":
                self.vohive.esim_download(
                    device_id,
                    str(data.get("smdp") or ""),
                    str(data.get("matching_id") or ""),
                    str(data.get("confirmation_code") or ""),
                )
                text = "eSIM 下载请求已执行，请稍后查看 Profile 列表。"
            elif action == "sms_retry":
                outbound = self.storage.row(
                    "SELECT * FROM outbound WHERE id=?", (int(data.get("outbound_id") or 0),)
                )
                if not outbound:
                    raise RuntimeError("没有找到原短信")
                self.send_sms_reply(chat_id, outbound["phone"], outbound["body"])
                text = "短信已重新提交。"
            else:
                raise RuntimeError("未知操作")
            self.storage.audit(action, device_id, "ok", json.dumps(data, ensure_ascii=False), str(chat_id))
            self.telegram.send_message(chat_id, text)
        except Exception as exc:
            self.storage.audit(action or "unknown", device_id, "failed", str(exc), str(chat_id))
            self.telegram.send_message(chat_id, "操作失败：%s" % exc)

    def handle_callback(self, callback):
        callback_id = str(callback.get("id") or "")
        sender = callback.get("from") or {}
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = int(chat.get("id") or 0)
        user_id = int(sender.get("id") or 0)
        message_id = int(message.get("message_id") or 0)
        data = str(callback.get("data") or "")
        if not chat_id or not self.is_allowed(chat_id, user_id):
            if callback_id:
                self.telegram.answer_callback_query(callback_id, "没有权限")
            if chat_id:
                self.security_alert(
                    "telegram:%s" % user_id,
                    "检测到未授权 Telegram 按钮操作。\nuser_id：%s\nchat_id：%s" % (user_id, chat_id),
                )
            return
        if callback_id:
            self.telegram.answer_callback_query(callback_id)

        if data == "menu|home":
            self.show_menu(chat_id, message_id)
            return
        if data.startswith("menu|contacts|"):
            self.show_contacts(chat_id, int(data.rsplit("|", 1)[1] or 0), message_id)
            return
        if data == "menu|send":
            self.set_pending_action(chat_id, user_id, "new_sms_phone")
            self.telegram.send_message(chat_id, "请输入收件人号码。\n发送 /cancel 可取消。")
            return
        if data == "menu|voicemail":
            self.telegram.send_message(chat_id, "正在获取最新留言...")
            self.send_voicemails(chat_id, limit=1)
            return
        if data == "menu|status":
            self.show_status(chat_id, message_id)
            return
        if data == "menu|tasks":
            self.show_tasks(chat_id, message_id)
            return
        if data == "menu|more":
            self.show_more(chat_id, message_id)
            return
        if data.startswith("thread|"):
            _, phone, offset = data.split("|", 2)
            self.show_thread(chat_id, phone, int(offset or 0), message_id)
            return
        if data.startswith("reply|"):
            phone = self.normalize_phone(data.split("|", 1)[1].strip())
            if not phone:
                self.telegram.send_message(chat_id, "没有找到要回复的号码。")
                return
            self.set_pending_reply(chat_id, user_id, phone)
            self.telegram.send_message(
                chat_id,
                "正在回复：%s\n请直接输入短信内容。\n发送 /cancel 可取消。" % self.contact_label(phone),
                reply_markup=self.pending_reply_markup(),
            )
            return
        if data == "cancel_reply":
            cleared = self.clear_pending_reply(chat_id, user_id)
            self.pop_pending_action(chat_id, user_id)
            self.telegram.send_message(chat_id, "已取消。" if cleared else "当前操作已取消。")
            return
        if data.startswith("contact_set|"):
            phone = self.normalize_phone(data.split("|", 1)[1])
            self.set_pending_action(chat_id, user_id, "contact_name", {"phone": phone})
            self.telegram.send_message(chat_id, "请直接输入 %s 的联系人姓名。" % phone)
            return
        if data.startswith("device_select|"):
            device_id = data.split("|", 1)[1]
            self.storage.set_setting("default_device:%s" % chat_id, device_id)
            self.storage.audit("device_select", device_id, actor=str(chat_id))
            self.telegram.send_message(chat_id, "已选择设备：" + device_id)
            return
        if data.startswith("reconnect|"):
            device_id = data.split("|", 1)[1]
            nonce = self.create_confirmation("reconnect", {"device_id": device_id}, chat_id, user_id)
            self.telegram.send_message(
                chat_id, "确认重新连接设备 %s 的 VoWiFi？" % device_id,
                reply_markup=self.confirmation_markup(nonce),
            )
            return
        if data.startswith("esim|"):
            self.show_esim(chat_id, data.split("|", 1)[1], message_id)
            return
        if data.startswith("esim_switch|"):
            _, device_id, iccid = data.split("|", 2)
            nonce = self.create_confirmation(
                "esim_switch", {"device_id": device_id, "iccid": iccid}, chat_id, user_id
            )
            self.telegram.send_message(
                chat_id, "确认切换 eSIM？\n设备：%s\nICCID：%s\n\n切换时网络会暂时中断。" % (device_id, iccid),
                reply_markup=self.confirmation_markup(nonce),
            )
            return
        if data.startswith("confirm|"):
            item = self.take_confirmation(data.split("|", 1)[1], chat_id, user_id)
            if not item:
                self.telegram.send_message(chat_id, "确认请求不存在或已过期。")
                return
            self.execute_confirmation(item, chat_id)
            return
        if data.startswith("confirm_cancel|"):
            self.take_confirmation(data.split("|", 1)[1], chat_id, user_id)
            self.telegram.send_message(chat_id, "操作已取消。")
            return
        if data.startswith("task_cancel|"):
            task_id = int(data.split("|", 1)[1])
            ok = self.storage.cancel_schedule(task_id, chat_id)
            self.storage.audit("schedule_cancel", str(task_id), "ok" if ok else "not_found", actor=str(chat_id))
            self.telegram.send_message(chat_id, "定时任务已取消。" if ok else "没有找到待执行任务。")
            return
        if data.startswith("sms_retry|"):
            outbound_id = int(data.split("|", 1)[1])
            outbound = self.storage.row("SELECT * FROM outbound WHERE id=?", (outbound_id,))
            if not outbound:
                self.telegram.send_message(chat_id, "没有找到原短信记录。")
                return
            nonce = self.create_confirmation(
                "sms_retry", {"outbound_id": outbound_id}, chat_id, user_id
            )
            self.telegram.send_message(
                chat_id,
                "确认重新发送？\n收件人：%s\n内容：%s" % (
                    self.contact_label(outbound["phone"]), str(outbound["body"])[:300]
                ),
                reply_markup=self.confirmation_markup(nonce),
            )
            return
        if data == "rules|list":
            rules = self.storage.list_rules()
            lines = ["通知规则"]
            names = {"blocked": "黑名单", "important": "重要联系人", "keyword": "重要关键词"}
            for rule in rules:
                lines.append("%s：%s" % (names.get(rule["kind"], rule["kind"]), rule["value"]))
            if not rules:
                lines.append("\n暂无自定义规则。")
            self.telegram.send_message(chat_id, "\n".join(lines))

    def handle_reply_prompt(self, chat_id, text, reply_to_message):
        prompt = str((reply_to_message or {}).get("text") or "")
        match = re.match(r"^回复给\s+(\S+)", prompt)
        if not match:
            return False
        body = str(text or "").strip()
        if not body:
            self.telegram.send_message(chat_id, "回复内容为空，短信未发送。")
            return True
        self.send_sms_reply(chat_id, match.group(1), body)
        return True

    def handle_pending_reply(self, chat_id, user_id, text):
        body = str(text or "").strip()
        if not body or body.startswith("/"):
            return False
        item = self.pop_pending_reply(chat_id, user_id)
        phone = str(item.get("phone") or "").strip()
        if not phone:
            return False
        self.send_sms_reply(chat_id, phone, body)
        return True

    def handle_pending_action(self, chat_id, user_id, text):
        key = self.pending_reply_key(chat_id, user_id)
        pending = self.state.data.setdefault("pending_actions", {})
        item = pending.get(key) or {}
        if not item or str(text or "").startswith("/"):
            return False
        action = item.get("action")
        data = item.get("data") or {}
        value = str(text or "").strip()
        if action == "new_sms_phone":
            phone = self.normalize_phone(value)
            if not re.match(r"^\+?\d{7,15}$", phone):
                self.telegram.send_message(chat_id, "号码格式不正确，请重新输入。")
                return True
            self.set_pending_action(chat_id, user_id, "new_sms_body", {"phone": phone})
            self.telegram.send_message(chat_id, "收件人：%s\n请直接输入短信内容。" % self.contact_label(phone))
            return True
        self.pop_pending_action(chat_id, user_id)
        if action == "new_sms_body":
            if not value:
                self.telegram.send_message(chat_id, "短信内容为空，已取消。")
                return True
            self.send_sms_reply(chat_id, str(data.get("phone") or ""), value)
            return True
        if action == "contact_name":
            phone = self.normalize_phone(data.get("phone") or "")
            self.storage.set_contact(phone, value[:80])
            self.storage.audit("contact_set", phone, "ok", value[:80], str(chat_id))
            self.telegram.send_message(chat_id, "联系人已保存：%s" % self.contact_label(phone))
            return True
        return False

    def voicemail_config(self):
        direct = {
            "username": env("VVM_USERNAME"),
            "server": env("VVM_SERVER"),
            "port": env_int("VVM_PORT", 993),
            "password": env("VVM_PASSWORD"),
        }
        if direct["username"] and direct["server"] and direct["password"]:
            return direct

        imsi = self.device_imsi()
        config = self.vohive.latest_voicemail_config(self.default_device_id, imsi)
        if config:
            return config
        for item in self.vohive.sms_contacts(self.default_device_id):
            if str(item.get("peer") or "") == "128":
                config = self.vohive.latest_voicemail_config(
                    self.default_device_id,
                    str(item.get("imsi") or ""),
                )
                if config:
                    return config
        return None

    def fetch_voicemails(self, limit=1):
        config = self.voicemail_config()
        if not config:
            raise RuntimeError("No Visual Voicemail config SMS found from 128.")
        socket.setdefaulttimeout(30)
        messages = []
        conn = imaplib.IMAP4_SSL(
            config["server"],
            int(config.get("port") or 993),
            ssl_context=ssl.create_default_context(),
        )
        try:
            conn.login(config["username"], config["password"])
            typ, _ = conn.select("INBOX", readonly=True)
            if typ != "OK":
                raise RuntimeError("Unable to select voicemail INBOX.")
            typ, data = conn.uid("search", None, "ALL")
            ids = data[0].split() if typ == "OK" and data and data[0] else []
            for msg_uid in reversed(ids):
                if len(messages) >= limit:
                    break
                uid_text = msg_uid.decode(errors="ignore")
                typ, fetched = conn.uid("fetch", msg_uid, "(RFC822)")
                if typ != "OK" or not fetched:
                    continue
                raw = None
                for part in fetched:
                    if isinstance(part, tuple) and part[1]:
                        raw = part[1]
                        break
                if not raw:
                    continue
                msg = email.message_from_bytes(raw, policy=email.policy.default)
                attachments = []
                parts = msg.walk() if msg.is_multipart() else [msg]
                for part in parts:
                    payload = part.get_payload(decode=True)
                    if not payload:
                        continue
                    ctype = (part.get_content_type() or "").lower()
                    filename = part.get_filename()
                    disposition = (part.get_content_disposition() or "").lower()
                    is_audio = ctype.startswith("audio/")
                    is_file = disposition == "attachment" or filename
                    if not (is_audio or is_file):
                        continue
                    ext = ".bin"
                    if ctype == "audio/amr":
                        ext = ".amr"
                    elif ctype == "audio/wav" or ctype == "audio/x-wav":
                        ext = ".wav"
                    elif ctype == "audio/mpeg":
                        ext = ".mp3"
                    elif ctype == "audio/3gpp":
                        ext = ".3gp"
                    fallback = f"voicemail-{uid_text}{ext}"
                    attachments.append(
                        {
                            "filename": safe_filename(filename, fallback),
                            "content_type": ctype,
                            "content": payload,
                        }
                    )
                messages.append(
                    {
                        "id": uid_text,
                        "from": str(msg.get("From") or ""),
                        "caller": voicemail_caller(msg.get("From") or ""),
                        "date": str(msg.get("Date") or ""),
                        "subject": str(msg.get("Subject") or "Voicemail"),
                        "attachments": attachments,
                    }
                )
            return messages
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def send_voicemails(
        self,
        chat_id,
        limit=1,
        unseen_only=False,
        mark_seen=False,
        quiet_empty=False,
        include_caption=True,
    ):
        items = self.fetch_voicemails(limit=limit)
        seen = self.state.data.setdefault("voicemail_seen", [])
        seen_set = set(str(x) for x in seen)
        if unseen_only:
            items = [item for item in items if str(item.get("id") or "") not in seen_set]
        if not items:
            if not quiet_empty:
                self.telegram.send_message(chat_id, "没有新的语音留言。")
            return 0
        sent_any = False
        sent_ids = []
        for item in items:
            caller = item.get('caller') or voicemail_caller(item.get('from'))
            header = (
                "语音留言\n"
                f"来电：{self.contact_label(caller)}\n"
                f"时间：{format_cn_time(item['date'])}"
            )
            if not item["attachments"]:
                self.telegram.send_message(chat_id, header + "\n\n没有找到音频附件。")
                continue
            for idx, attachment in enumerate(item["attachments"], 1):
                caption = header
                if len(item["attachments"]) > 1:
                    caption += f"\n片段：{idx}/{len(item['attachments'])}"
                if self.transcriber.available:
                    try:
                        transcript = self.transcriber.transcribe(
                            attachment["content"], attachment["filename"]
                        )
                        if transcript:
                            caption += "\n\n文字：" + transcript[:700]
                            self.storage.add_digest("voicemail", str(caller), transcript[:300])
                    except Exception as exc:
                        print("voicemail transcription failed: %s" % exc, file=sys.stderr, flush=True)
                self.telegram.send_document(
                    chat_id,
                    attachment["filename"],
                    attachment["content"],
                    caption=caption if include_caption else "",
                )
                sent_any = True
            sent_ids.append(str(item.get("id") or ""))
        if not sent_any:
            if not quiet_empty:
                self.telegram.send_message(chat_id, "语音信箱可访问，但没有找到音频附件。")
            return 0
        if mark_seen:
            for item_id in sent_ids:
                if item_id and item_id not in seen_set:
                    seen.append(item_id)
                    seen_set.add(item_id)
            self.state.data["voicemail_seen"] = seen[-200:]
            self.state.save()
        return len(sent_ids)

    def send_new_voicemails_to_admins(self, limit=5):
        items = self.fetch_voicemails(limit=limit)
        seen = self.state.data.setdefault("voicemail_seen", [])
        seen_set = set(str(x) for x in seen)
        new_ids = [str(item.get("id") or "") for item in items if str(item.get("id") or "") not in seen_set]
        if not new_ids:
            return 0
        total = 0
        for chat_id in self.admin_chat_ids():
            total += self.send_voicemails(
                chat_id,
                limit=limit,
                unseen_only=True,
                mark_seen=False,
                quiet_empty=True,
                include_caption=True,
            )
        if total > 0:
            for item_id in new_ids:
                if item_id and item_id not in seen_set:
                    seen.append(item_id)
                    seen_set.add(item_id)
            self.state.data["voicemail_seen"] = seen[-200:]
            self.state.save()
        return total

    def handle_update(self, update):
        if update.get("callback_query"):
            self.handle_callback(update.get("callback_query") or {})
            return

        message = update.get("message") or {}
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        chat_id = int(chat.get("id") or 0)
        user_id = int(sender.get("id") or 0)
        text = str(message.get("text") or "").strip()
        if not chat_id or not text:
            return
        print(f"telegram command chat={chat_id} user={user_id} text={text[:80]!r}", flush=True)

        if text.startswith("/id"):
            self.telegram.send_message(
                chat_id,
                f"chat_id：{chat_id}\nuser_id：{user_id}",
            )
            return

        if not self.is_allowed(chat_id, user_id):
            self.security_alert(
                "telegram:%s" % user_id,
                "检测到未授权 Telegram 消息。\nuser_id：%s\nchat_id：%s" % (user_id, chat_id),
            )
            self.telegram.send_message(
                chat_id,
                f"没有权限。\nchat_id：{chat_id}\nuser_id：{user_id}",
            )
            return

        if text.startswith("/cancel"):
            self.clear_pending_reply(chat_id, user_id)
            self.pop_pending_action(chat_id, user_id)
            self.telegram.send_message(chat_id, "当前操作已取消。")
            return

        if self.handle_pending_action(chat_id, user_id, text):
            return

        if self.handle_pending_reply(chat_id, user_id, text):
            return

        if not text.startswith("/") and self.handle_reply_prompt(chat_id, text, message.get("reply_to_message")):
            return

        if text.startswith("/start") or text.startswith("/menu"):
            self.show_menu(chat_id)
            return

        if text.startswith("/help"):
            self.telegram.send_message(
                chat_id,
                "可用命令\n\n"
                "/menu 打开中文主菜单\n"
                "/status 查看设备状态\n"
                "/contacts 查看最近联系人\n"
                "/thread 号码 查看会话\n"
                "/voicemail 获取最新留言\n"
                "/send 号码 内容 发送短信\n"
                "/contact 号码 姓名 保存联系人\n"
                "/note 号码 备注 保存备注\n"
                "/search 关键词 搜索联系人\n"
                "/schedule 日期 时间 号码 内容\n"
                "/tasks 查看定时任务\n"
                "/quiet 22:00 08:00 设置安静时段\n"
                "/digest 09:00 设置每日摘要\n"
                "/ussd 指令 查询 USSD\n"
                "/esim 查看 eSIM\n"
                "/rules 查看通知规则\n"
                "/audit 查看操作记录\n"
                "/cancel 取消当前回复\n"
                "/id 查看当前 Telegram ID",
            )
            return

        if text.startswith("/status"):
            self.show_status(chat_id)
            return

        if text.startswith("/contacts"):
            self.show_contacts(chat_id)
            return

        match = re.match(r"^/voicemail(?:\s+(\d+))?$", text, re.S)
        if match:
            limit = max(1, min(5, int(match.group(1) or "1")))
            self.telegram.send_message(chat_id, f"正在获取最近 {limit} 条留言...")
            try:
                self.send_voicemails(chat_id, limit=limit)
            except Exception as exc:
                traceback.print_exc()
                self.telegram.send_message(chat_id, f"获取留言失败：{type(exc).__name__}: {exc}")
            return

        match = re.match(r"^/thread\s+(\S+)(?:\s+(\d+))?$", text, re.S)
        if match:
            phone = self.normalize_phone(match.group(1))
            self.show_thread(chat_id, phone, max(0, int(match.group(2) or "0")))
            return

        match = re.match(r"^/contact\s+(\S+)\s+(.+)$", text, re.S)
        if match:
            phone = self.normalize_phone(match.group(1))
            self.storage.set_contact(phone, match.group(2).strip()[:80])
            self.storage.audit("contact_set", phone, actor=str(chat_id))
            self.telegram.send_message(chat_id, "联系人已保存：" + self.contact_label(phone))
            return

        match = re.match(r"^/note\s+(\S+)\s+(.+)$", text, re.S)
        if match:
            phone = self.normalize_phone(match.group(1))
            current = self.storage.contact(phone) or {}
            self.storage.set_contact(phone, current.get("name") or phone, match.group(2).strip()[:300])
            self.storage.audit("contact_note", phone, actor=str(chat_id))
            self.telegram.send_message(chat_id, "联系人备注已保存。")
            return

        match = re.match(r"^/search\s+(.+)$", text, re.S)
        if match:
            results = self.storage.contacts(search=match.group(1).strip(), limit=20)
            if not results:
                self.telegram.send_message(chat_id, "没有找到匹配联系人。")
            else:
                rows = []
                for item in results:
                    rows.append([{
                        "text": self.contact_label(item["phone"]),
                        "callback_data": "thread|%s|0" % item["phone"],
                    }])
                self.telegram.send_message(
                    chat_id, "联系人搜索结果", reply_markup={"inline_keyboard": rows}
                )
            return

        match = re.match(r"^/deletecontact\s+(\S+)$", text)
        if match:
            phone = self.normalize_phone(match.group(1))
            self.storage.delete_contact(phone)
            self.storage.audit("contact_delete", phone, actor=str(chat_id))
            self.telegram.send_message(chat_id, "联系人姓名已删除，短信记录不会删除。")
            return

        parsed_sms = parse_sms_command(text)
        if text.startswith("/send") or text.startswith("/reply"):
            if not parsed_sms:
                self.telegram.send_message(
                    chat_id,
                    "格式：\n/send 号码 内容\n\n例如：\n/send 7810000000 测试",
                )
                return
            raw_phone, body = parsed_sms
            self.send_sms_reply(chat_id, raw_phone, body)
            return

        match = re.match(r"^/schedule\s+(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})\s+(\S+)\s+(.+)$", text, re.S)
        if match:
            try:
                run_dt = datetime.strptime(match.group(1) + " " + match.group(2), "%Y-%m-%d %H:%M").replace(tzinfo=CN_TZ)
                run_at = int(run_dt.timestamp())
                if run_at <= int(time.time()):
                    raise ValueError("时间必须晚于现在")
                phone = self.normalize_phone(match.group(3))
                task_id = self.storage.add_schedule(
                    run_at, phone, match.group(4).strip(), self.choose_device(chat_id), chat_id
                )
                self.storage.audit("schedule_add", str(task_id), "ok", phone, str(chat_id))
                self.telegram.send_message(
                    chat_id,
                    "定时短信已创建\n任务：#%s\n时间：%s\n收件人：%s" % (
                        task_id, run_dt.strftime("%Y年%m月%d日 %H:%M"), self.contact_label(phone)
                    ),
                )
            except Exception as exc:
                self.telegram.send_message(chat_id, "创建失败：%s\n格式：/schedule 2026-07-12 09:30 号码 内容" % exc)
            return

        if text.startswith("/tasks"):
            self.show_tasks(chat_id)
            return

        match = re.match(r"^/quiet\s+(\S+)(?:\s+(\S+))?$", text)
        if match:
            if match.group(1).lower() == "off":
                self.storage.set_setting("quiet_start", "")
                self.storage.set_setting("quiet_end", "")
                self.telegram.send_message(chat_id, "安静时段已关闭。")
            elif parse_hhmm(match.group(1)) is not None and parse_hhmm(match.group(2)) is not None:
                self.storage.set_setting("quiet_start", match.group(1))
                self.storage.set_setting("quiet_end", match.group(2))
                self.telegram.send_message(chat_id, "安静时段：%s 至 %s（北京时间）" % (match.group(1), match.group(2)))
            else:
                self.telegram.send_message(chat_id, "格式：/quiet 22:00 08:00\n关闭：/quiet off")
            return

        match = re.match(r"^/digest\s+(\S+)$", text)
        if match:
            value = match.group(1)
            if value.lower() == "off":
                self.storage.set_setting("digest_time", "")
                self.telegram.send_message(chat_id, "每日摘要已关闭。")
            elif parse_hhmm(value) is not None:
                self.storage.set_setting("digest_time", value)
                self.telegram.send_message(chat_id, "每日摘要时间：%s（北京时间）" % value)
            else:
                self.telegram.send_message(chat_id, "格式：/digest 09:00\n关闭：/digest off")
            return

        for command, kind, enabled in [
            ("block", "blocked", True), ("unblock", "blocked", False),
            ("important", "important", True), ("normal", "important", False),
        ]:
            match = re.match(r"^/%s\s+(\S+)$" % command, text)
            if match:
                phone = self.normalize_phone(match.group(1))
                if enabled:
                    self.storage.set_rule(kind, phone)
                else:
                    self.storage.delete_rule(kind, phone)
                self.storage.audit("rule_%s" % command, phone, actor=str(chat_id))
                self.telegram.send_message(chat_id, "规则已更新：" + self.contact_label(phone))
                return

        match = re.match(r"^/keyword\s+(.+)$", text, re.S)
        if match:
            self.storage.set_rule("keyword", match.group(1).strip()[:100])
            self.telegram.send_message(chat_id, "重要关键词已添加。")
            return

        if text.startswith("/rules"):
            rules = self.storage.list_rules()
            lines = ["通知规则"] + ["%s：%s" % (r["kind"], r["value"]) for r in rules]
            self.telegram.send_message(chat_id, "\n".join(lines) if rules else "暂无自定义规则。")
            return

        match = re.match(r"^/ussd\s+(.+)$", text, re.S)
        if match:
            command = match.group(1).strip()
            nonce = self.create_confirmation(
                "ussd", {"device_id": self.choose_device(chat_id), "command": command}, chat_id, user_id
            )
            self.telegram.send_message(
                chat_id, "确认执行 USSD 指令？\n\n" + command,
                reply_markup=self.confirmation_markup(nonce),
            )
            return

        if text.startswith("/devices"):
            self.show_status(chat_id)
            return

        if text.startswith("/esim") and not text.startswith("/esim_"):
            self.show_esim(chat_id, self.choose_device(chat_id))
            return

        match = re.match(r"^/esim_delete\s+(\S+)$", text)
        if match:
            nonce = self.create_confirmation(
                "esim_delete",
                {"device_id": self.choose_device(chat_id), "iccid": match.group(1)},
                chat_id, user_id,
            )
            self.telegram.send_message(
                chat_id, "高风险操作：确认永久删除 eSIM Profile？\nICCID：" + match.group(1),
                reply_markup=self.confirmation_markup(nonce),
            )
            return

        match = re.match(r"^/esim_download\s+(\S+)(?:\s+(\S+))?(?:\s+(\S+))?$", text)
        if match:
            nonce = self.create_confirmation(
                "esim_download",
                {
                    "device_id": self.choose_device(chat_id), "smdp": match.group(1),
                    "matching_id": match.group(2) or "", "confirmation_code": match.group(3) or "",
                },
                chat_id, user_id,
            )
            self.telegram.send_message(
                chat_id, "确认下载 eSIM？\nSM-DP+：" + match.group(1),
                reply_markup=self.confirmation_markup(nonce),
            )
            return

        if text.startswith("/audit"):
            rows = self.storage.recent_audit(15)
            lines = ["最近操作记录"]
            for row in rows:
                dt = datetime.fromtimestamp(int(row["occurred_at"]), CN_TZ).strftime("%m-%d %H:%M")
                lines.append("%s  %s  %s  %s" % (dt, row["action"], row["target"], row["result"]))
            self.telegram.send_message(chat_id, "\n".join(lines))
            return

        command = text.split()[0].split("@", 1)[0]
        prompts = {
            "/search": "格式：/search 姓名或备注关键词",
            "/contact": "格式：/contact 号码 姓名",
            "/schedule": "格式：/schedule 2026-07-12 09:30 号码 内容",
            "/quiet": "格式：/quiet 22:00 08:00\n关闭：/quiet off",
            "/digest": "格式：/digest 09:00\n关闭：/digest off",
            "/ussd": "格式：/ussd *123#",
        }
        if command in prompts:
            self.telegram.send_message(chat_id, prompts[command])
            return

        self.telegram.send_message(chat_id, "没看懂。发送 /help 查看用法。")

    def poll_sms(self):
        contacts = []
        devices = self.vohive.devices()
        device_ids = [str(d.get("id") or "") for d in devices if d.get("running")]
        if not device_ids:
            device_ids = [self.default_device_id] if self.default_device_id else [""]
        for selected_device in device_ids:
            for contact in self.vohive.sms_contacts(selected_device):
                item = dict(contact)
                item.setdefault("device_id", selected_device)
                contacts.append(item)
        seen = self.state.data.setdefault("sms_seen", {})
        first_run = not bool(seen)
        changed = False
        for item in contacts:
            peer = str(item.get("peer") or "")
            imsi = str(item.get("imsi") or "")
            device_id = str(item.get("device_id") or self.default_device_id or "")
            key = f"{device_id}|{imsi}|{peer}"
            last_id = int(item.get("last_sms_id") or 0)
            old_id = int(seen.get(key) or 0)
            if last_id <= old_id:
                continue
            messages = self.vohive.sms_thread(peer, device_id=device_id, imsi=imsi, limit=20)
            new_messages = [
                m for m in messages
                if int(m.get("id") or 0) > old_id and int(m.get("type") or 0) == 1
            ]
            if first_run and not self.forward_existing:
                seen[key] = last_id
                changed = True
                continue
            for msg in new_messages:
                content = str(msg.get("content") or "")
                is_voicemail_notice = peer == "128" and (
                    parse_mbox_update(content) is not None or not content.strip()
                )
                if is_voicemail_notice:
                    try:
                        sent = self.send_new_voicemails_to_admins(limit=5)
                        print(f"voicemail notice handled peer=128 sent_audio={sent}", flush=True)
                    except Exception:
                        traceback.print_exc()
                    continue
                phone = self.normalize_phone(peer)
                smart = classify_sms(content)
                blocked = self.storage.has_rule("blocked", phone)
                important = self.storage.has_rule("important", phone)
                for rule in self.storage.list_rules("keyword"):
                    if str(rule.get("value") or "").lower() in content.lower():
                        important = True
                        break
                title = "新短信"
                if smart["category"] != "普通":
                    title += " · " + smart["category"]
                text = (
                    f"{title}\n"
                    f"来自：{self.contact_label(phone)}\n"
                    f"时间：{format_cn_time(msg.get('timestamp'))}\n\n"
                    f"{content}"
                )
                rows = []
                if smart["otp"]:
                    rows.append([{"text": "复制验证码 " + smart["otp"], "copy_text": {"text": smart["otp"]}}])
                rows.append([
                    {"text": "回复", "callback_data": "reply|" + phone},
                    {"text": "查看会话", "callback_data": "thread|" + phone + "|0"},
                ])
                markup = {"inline_keyboard": rows}
                quiet = in_quiet_hours(
                    self.storage.get_setting("quiet_start", ""),
                    self.storage.get_setting("quiet_end", ""),
                )
                if blocked:
                    self.storage.add_digest("blocked_sms", phone, content[:300])
                    self.storage.audit("sms_suppressed", phone, "blocked")
                elif quiet and not important and not smart["otp"]:
                    self.storage.add_digest("sms", phone, "%s：%s" % (smart["category"], content[:300]))
                else:
                    self.send_admins(text, reply_markup=markup)
                self.storage.audit("sms_receive", phone, "important" if important else smart["category"])
            seen[key] = max(last_id, old_id)
            changed = True
        if changed:
            self.state.save()

    def poll_calls(self):
        if "call_journal_since" not in self.state.data:
            self.state.data["call_journal_since"] = int(time.time())
            self.state.data.setdefault("call_seen", [])
            self.state.save()
            return

        since = int(self.state.data.get("call_journal_since") or (time.time() - 60))
        cmd = [
            "journalctl",
            "-u",
            "vohive",
            "--since",
            f"@{since}",
            "-o",
            "short-unix",
            "--no-pager",
        ]
        try:
            output = subprocess.check_output(
                cmd,
                stderr=subprocess.DEVNULL,
                timeout=10,
            ).decode("utf-8", errors="replace")
        except Exception:
            traceback.print_exc()
            return

        seen = self.state.data.setdefault("call_seen", [])
        seen_set = set(seen)
        max_ts = since
        changed = False
        for line in output.splitlines():
            ts_match = re.match(r"^(\d+(?:\.\d+)?)\s+", line)
            if ts_match:
                max_ts = max(max_ts, int(float(ts_match.group(1))) + 1)
            if "IMS 来电 INVITE" not in line:
                continue
            call_id_match = re.search(r'"call_id":\s*"([^"]+)"', line)
            from_match = re.search(r'"from":\s*"<sip:([^@;>]+)', line)
            call_id = call_id_match.group(1) if call_id_match else str(hash(line))
            caller = self.normalize_phone(from_match.group(1)) if from_match else "unknown"
            if call_id in seen_set:
                continue
            seen.append(call_id)
            seen = seen[-100:]
            seen_set.add(call_id)
            changed = True
            occurred_at = int(float(ts_match.group(1))) if ts_match else int(time.time())
            is_new, repeat_count = self.storage.register_call(call_id, caller, occurred_at)
            important = self.storage.has_rule("important", caller)
            quiet = in_quiet_hours(
                self.storage.get_setting("quiet_start", ""),
                self.storage.get_setting("quiet_end", ""),
            )
            if not is_new:
                self.storage.add_digest("repeat_call", caller, "短时间内来电 %s 次" % repeat_count, occurred_at)
                continue
            text = (
                "来电\n"
                f"号码：{self.contact_label(caller)}\n"
                f"时间：{format_cn_time(datetime.fromtimestamp(occurred_at, timezone.utc).isoformat())}\n"
                "状态：当前不能接听。若对方留言，会直接发送语音。"
            )
            if quiet and not important:
                self.storage.add_digest("call", caller, "未接来电", occurred_at)
            else:
                self.send_admins(text, reply_markup=self.reply_button(caller))
            self.storage.audit("call_receive", caller, "important" if important else "normal")
        if max_ts > since or changed:
            self.state.data["call_journal_since"] = max_ts
            self.state.data["call_seen"] = seen
            self.state.save()

    def poll_delivery(self):
        now = int(time.time())
        terminal_success = {"delivered", "delivery_success", "success", "completed"}
        terminal_failed = {"failed", "error", "rejected", "expired", "undeliverable"}
        for item in self.storage.pending_outbound():
            message_id = str(item.get("message_id") or "")
            age = now - int(item.get("created_at") or now)
            if not message_id:
                if age > 300:
                    self.storage.update_outbound(item["id"], item["status"], terminal=True)
                continue
            try:
                result = self.vohive.sms_delivery(message_id)
                delivery = (result or {}).get("delivery") or {}
                status = str(
                    delivery.get("state") or delivery.get("status") or
                    (result or {}).get("status") or item.get("status") or "pending"
                ).lower()
                terminal = status in terminal_success or status in terminal_failed or age > 86400
                changed = status != str(item.get("status") or "").lower()
                self.storage.update_outbound(item["id"], status, result, terminal=terminal)
                if changed:
                    cn_status = {
                        "delivered": "已送达", "delivery_success": "已送达", "success": "成功",
                        "completed": "已完成", "failed": "失败", "error": "失败",
                        "rejected": "被拒绝", "expired": "已过期", "undeliverable": "无法送达",
                        "pending": "等待投递", "sent": "已发送",
                    }.get(status, status)
                    reason = str(
                        delivery.get("reason") or delivery.get("error") or delivery.get("message") or
                        (result or {}).get("reason") or (result or {}).get("error") or ""
                    )
                    text = (
                        "短信状态：%s\n收件人：%s\n更新时间：%s"
                        % (cn_status, self.contact_label(item["phone"]), now_cn().strftime("%Y年%m月%d日 %H:%M:%S"))
                    )
                    if reason:
                        text += "\n原因：" + reason[:500]
                    retry_markup = None
                    if status in terminal_failed:
                        retry_markup = {"inline_keyboard": [[{
                            "text": "重新发送", "callback_data": "sms_retry|%s" % item["id"]
                        }]]}
                    try:
                        if int(item.get("telegram_message_id") or 0):
                            self.telegram.edit_message(
                                int(item["chat_id"]), int(item["telegram_message_id"]), text,
                                reply_markup=retry_markup,
                            )
                        else:
                            self.telegram.send_message(int(item["chat_id"]), text, reply_markup=retry_markup)
                    except Exception:
                        self.telegram.send_message(int(item["chat_id"]), text, reply_markup=retry_markup)
                    self.storage.audit("sms_delivery", item["phone"], status, message_id)
            except Exception as exc:
                if age > 86400:
                    self.storage.update_outbound(item["id"], "unknown", terminal=True, error=str(exc))
                print("delivery poll failed id=%s: %s" % (message_id, exc), file=sys.stderr, flush=True)

    def poll_health(self):
        devices = self.vohive.devices()
        health = self.state.data.setdefault("health", {})
        now = int(time.time())
        changed = False
        for dev in devices:
            device_id = str(dev.get("id") or "")
            if not device_id:
                continue
            runtime = dev.get("vowifi_runtime") or {}
            running = bool(dev.get("running"))
            healthy = bool(dev.get("healthy"))
            control_online = bool(dev.get("control_online"))
            vowifi_enabled = bool(dev.get("vowifi_enabled"))
            reason = ""
            reconnect_allowed = False
            if not running:
                reason = "device_stopped"
            elif not healthy:
                reason = "device_unhealthy"
            elif not control_online:
                reason = "control_offline"
            elif vowifi_enabled and not runtime:
                reason = "runtime_missing"
                reconnect_allowed = True
            elif vowifi_enabled and not runtime.get("tunnel_ready"):
                reason = "tunnel_rebuilding"
                reconnect_allowed = True
            elif vowifi_enabled and not runtime.get("ims_ready"):
                reason = "ims_registering"
            elif vowifi_enabled and not runtime.get("sms_ready"):
                reason = "sms_initializing"
            elif not dev.get("sms_enabled"):
                reason = "sms_unavailable"
            modem = dev.get("modem") or {}
            signal = modem.get("signal_dbm")
            entry = health.setdefault(device_id, {
                "failures": 0, "alerted": False, "last_reconnect": 0, "weak_signal": 0,
                "degraded_since": 0, "degraded_reason": "",
            })
            was_alerted = bool(entry.get("alerted"))
            if not reason:
                degraded_since = int(entry.get("degraded_since") or 0)
                entry["failures"] = 0
                entry["degraded_since"] = 0
                entry["degraded_reason"] = ""
                if was_alerted:
                    self.send_admins("设备已恢复\n" + self.format_device(dev))
                    self.storage.audit(
                        "health_recovered", device_id, detail="duration=%ss" % max(0, now - degraded_since)
                    )
                    entry["alerted"] = False
                elif degraded_since:
                    self.storage.audit(
                        "health_transient_recovered", device_id,
                        detail="duration=%ss" % max(0, now - degraded_since),
                    )
                changed = True
            else:
                if str(entry.get("degraded_reason") or "") != reason:
                    entry["degraded_since"] = now
                    entry["degraded_reason"] = reason
                    entry["failures"] = 0
                    entry["alerted"] = False
                    self.storage.audit("health_degraded", device_id, "pending", reason)
                entry["failures"] = int(entry.get("failures") or 0) + 1
                degraded_for = now - int(entry.get("degraded_since") or now)
                if degraded_for >= self.health_alert_grace_seconds and not entry.get("alerted"):
                    self.send_admins(
                        "设备持续异常\n原因：%s\n持续：%s 秒\n%s"
                        % (reason, degraded_for, self.format_device(dev))
                    )
                    self.storage.audit(
                        "health_alert", device_id, "failed",
                        "reason=%s duration=%ss" % (reason, degraded_for),
                    )
                    entry["alerted"] = True
                if (
                    reconnect_allowed and degraded_for >= self.auto_reconnect_grace_seconds and
                    now - int(entry.get("last_reconnect") or 0) >= self.auto_reconnect_cooldown_seconds
                ):
                    try:
                        self.vohive.reconnect_vowifi(device_id)
                        entry["last_reconnect"] = now
                        self.storage.audit(
                            "auto_reconnect", device_id, detail="reason=%s duration=%ss" % (reason, degraded_for)
                        )
                    except Exception as exc:
                        self.storage.audit(
                            "auto_reconnect", device_id, "failed",
                            "reason=%s duration=%ss error=%s" % (reason, degraded_for, exc),
                        )
                changed = True
            cellular_registered = bool(
                dev.get("network_connected") or modem.get("ps_attached") or
                int(modem.get("reg_status") or 0) in (1, 5)
            )
            if cellular_registered and signal is not None and int(signal) <= -115:
                entry["weak_signal"] = int(entry.get("weak_signal") or 0) + 1
                if entry["weak_signal"] == 10:
                    self.send_admins("信号持续较弱\n设备：%s\n信号：%s dBm" % (device_id, signal))
            else:
                entry["weak_signal"] = 0
        known_ids = {str(d.get("id") or "") for d in devices}
        for missing_id in set(health) - known_ids:
            entry = health[missing_id]
            entry["failures"] = int(entry.get("failures") or 0) + 1
            if entry["failures"] >= 3 and not entry.get("alerted"):
                self.send_admins("设备离线\n设备：%s\n状态：VoHive 未发现该设备" % missing_id)
                entry["alerted"] = True
                self.storage.audit("device_missing", missing_id, "failed")
            changed = True
        if changed:
            self.state.save()

    def poll_security_events(self):
        now = int(time.time())
        since = int(self.state.data.get("security_journal_since") or 0)
        if not since:
            self.state.data["security_journal_since"] = now
            self.state.save()
            return
        command = [
            "journalctl", "-u", "vohive", "-u", "ssh", "--since", "@%s" % since,
            "-o", "short-unix", "--no-pager",
        ]
        try:
            output = subprocess.check_output(
                command, stderr=subprocess.DEVNULL, timeout=10
            ).decode("utf-8", errors="replace")
        except Exception:
            return
        max_ts = since
        patterns = (
            "invalid_credentials", "invalid credentials", "unauthorized",
            "failed password", "invalid user", "authentication failure",
        )
        for line in output.splitlines():
            match = re.match(r"^(\d+(?:\.\d+)?)\s+", line)
            if match:
                max_ts = max(max_ts, int(float(match.group(1))) + 1)
            lower = line.lower()
            if not any(pattern in lower for pattern in patterns):
                continue
            ip_match = re.search(r"(?:from|ip[=: ]+)\s*([0-9a-f:.]+)", line, re.I)
            source = ip_match.group(1) if ip_match else "unknown"
            self.security_alert(
                "login:" + source,
                "检测到登录或认证失败。\n来源：%s\n记录：%s" % (source, line[-350:]),
            )
        self.state.data["security_journal_since"] = max(max_ts, now)
        self.state.save()

    def send_digest(self):
        items = self.storage.digest_items()
        if not items:
            return 0
        lines = ["每日摘要", now_cn().strftime("%Y年%m月%d日"), ""]
        for item in items[:50]:
            dt = datetime.fromtimestamp(int(item["occurred_at"]), CN_TZ).strftime("%H:%M")
            label = self.contact_label(item.get("source") or "") if item.get("source") else "-"
            lines.append("%s  %s  %s\n%s" % (dt, item["kind"], label, item["summary"][:200]))
        self.send_admins("\n\n".join(lines))
        self.storage.mark_digest_sent([item["id"] for item in items])
        self.storage.audit("digest_send", str(len(items)))
        return len(items)

    def poll_automations(self):
        for task in self.storage.due_schedules():
            try:
                result = self.vohive.send_sms(
                    task["phone"], task["body"], device_id=task.get("device_id") or self.choose_device(task["chat_id"])
                )
                self.storage.add_outbound(
                    result if isinstance(result, dict) else {}, task["phone"], task["body"],
                    task.get("device_id") or "", int(task["chat_id"]), 0,
                )
                self.storage.finish_schedule(task["id"], "sent")
                self.storage.audit("schedule_run", str(task["id"]), "sent", task["phone"])
                self.telegram.send_message(
                    int(task["chat_id"]), "定时短信已提交\n任务：#%s\n收件人：%s" % (
                        task["id"], self.contact_label(task["phone"])
                    )
                )
            except Exception as exc:
                self.storage.finish_schedule(task["id"], "failed", str(exc))
                self.storage.audit("schedule_run", str(task["id"]), "failed", str(exc))
                self.telegram.send_message(int(task["chat_id"]), "定时短信失败\n任务：#%s\n原因：%s" % (task["id"], exc))

        digest_time = self.storage.get_setting("digest_time", env("DIGEST_DEFAULT_TIME", "09:00"))
        digest_minute = parse_hhmm(digest_time)
        current = now_cn()
        today = current.strftime("%Y-%m-%d")
        if digest_minute is not None and current.hour * 60 + current.minute >= digest_minute:
            if self.storage.get_setting("digest_last_date", "") != today:
                self.send_digest()
                self.storage.set_setting("digest_last_date", today)

    def run(self):
        print("vohive telegram bot started", flush=True)
        try:
            self.telegram.set_commands([
                ("menu", "打开中文主菜单"),
                ("contacts", "查看最近短信"),
                ("search", "搜索联系人"),
                ("contact", "保存联系人姓名"),
                ("send", "发送短信"),
                ("voicemail", "获取语音留言"),
                ("status", "查看设备状态"),
                ("schedule", "新建定时短信"),
                ("tasks", "查看定时任务"),
                ("quiet", "设置安静时段"),
                ("digest", "设置每日摘要"),
                ("ussd", "执行 USSD 查询"),
                ("esim", "查看 eSIM"),
                ("rules", "查看通知规则"),
                ("audit", "查看操作记录"),
                ("help", "查看全部用法"),
                ("cancel", "取消当前操作"),
            ])
        except Exception:
            traceback.print_exc()
        self.storage.audit("bot_start", result="ok", detail="v2.2")
        while True:
            try:
                now = time.time()
                if now >= self.next_call_poll:
                    self.poll_calls()
                    self.next_call_poll = now + self.call_poll_seconds

                if now >= self.next_sms_poll:
                    self.poll_sms()
                    self.next_sms_poll = now + self.sms_poll_seconds

                if now >= self.next_health_poll:
                    self.poll_health()
                    self.poll_security_events()
                    self.next_health_poll = now + self.health_poll_seconds

                if now >= self.next_delivery_poll:
                    self.poll_delivery()
                    self.next_delivery_poll = now + self.delivery_poll_seconds

                if now >= self.next_automation_poll:
                    self.poll_automations()
                    self.next_automation_poll = now + self.automation_poll_seconds

                offset = int(self.state.data.get("telegram_offset") or 0)
                updates = self.telegram.get_updates(offset, timeout_seconds=25)
                for update in updates:
                    update_id = int(update.get("update_id") or 0)
                    self.state.data["telegram_offset"] = max(
                        int(self.state.data.get("telegram_offset") or 0),
                        update_id + 1,
                    )
                    self.handle_update(update)
                    self.state.save()
            except KeyboardInterrupt:
                raise
            except Exception:
                traceback.print_exc()
                time.sleep(5)


if __name__ == "__main__":
    Bot().run()
