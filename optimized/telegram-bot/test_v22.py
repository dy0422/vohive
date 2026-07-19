import os
import tempfile
import time
import unittest
from datetime import datetime, timezone, timedelta

from bot import Bot, classify_sms, in_quiet_hours, parse_hhmm
from storage import Storage


CN_TZ = timezone(timedelta(hours=8))


class HelpersTest(unittest.TestCase):
    def test_classifies_otp(self):
        result = classify_sms("Your verification code is 482913. Do not share it.")
        self.assertEqual(result["category"], "验证码")
        self.assertEqual(result["otp"], "482913")

    def test_quiet_hours_cross_midnight(self):
        self.assertTrue(in_quiet_hours("22:00", "08:00", datetime(2026, 7, 11, 23, 0, tzinfo=CN_TZ)))
        self.assertTrue(in_quiet_hours("22:00", "08:00", datetime(2026, 7, 11, 7, 59, tzinfo=CN_TZ)))
        self.assertFalse(in_quiet_hours("22:00", "08:00", datetime(2026, 7, 11, 12, 0, tzinfo=CN_TZ)))
        self.assertIsNone(parse_hhmm("25:00"))


class StorageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Storage(os.path.join(self.tmp.name, "bot.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_contacts_and_rules(self):
        self.store.set_contact("+17810000000", "测试联系人", "备注")
        self.assertEqual(self.store.contact_name("+17810000000"), "测试联系人")
        self.assertEqual(self.store.contacts(search="备注")[0]["phone"], "+17810000000")
        self.store.set_rule("important", "+17810000000")
        self.assertTrue(self.store.has_rule("important", "+17810000000"))
        self.store.delete_rule("important", "+17810000000")
        self.assertFalse(self.store.has_rule("important", "+17810000000"))

    def test_schedule_lifecycle(self):
        task_id = self.store.add_schedule(100, "+17810000000", "hello", "dev1", 123)
        due = self.store.due_schedules(now=101)
        self.assertEqual([row["id"] for row in due], [task_id])
        self.assertTrue(self.store.cancel_schedule(task_id, 123))
        self.assertEqual(self.store.due_schedules(now=101), [])

    def test_outbound_and_digest(self):
        row_id = self.store.add_outbound(
            {"message_id": "m1", "status": "submitted"},
            "+17810000000", "hello", "dev1", 123, 456,
        )
        self.assertEqual(self.store.pending_outbound()[0]["id"], row_id)
        self.store.update_outbound(row_id, "delivered", {"status": "ok"}, terminal=True)
        self.assertEqual(self.store.pending_outbound(), [])
        self.store.add_digest("sms", "+17810000000", "test")
        items = self.store.digest_items()
        self.assertEqual(len(items), 1)
        self.store.mark_digest_sent([items[0]["id"]])
        self.assertEqual(self.store.digest_items(), [])

    def test_call_aggregation(self):
        first, count = self.store.register_call("a", "+17810000000", 1000)
        second, count2 = self.store.register_call("b", "+17810000000", 1100)
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(count2, 2)


class FakeState:
    def __init__(self):
        self.data = {}

    def save(self):
        pass


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.edited = []

    def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        self.sent.append((chat_id, text, reply_markup))
        return {"message_id": 77}

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append((chat_id, message_id, text, reply_markup))
        return True


class FakeVoHive:
    def __init__(self):
        self.reconnects = []
        self.delivery = {"status": "delivered", "delivery": {"state": "delivered"}}
        self.device_list = []

    def send_sms(self, phone, body, device_id="", imsi=""):
        return {"message_id": "m1", "status": "submitted", "parts_total": 1}

    def sms_delivery(self, message_id):
        return self.delivery

    def devices(self):
        return self.device_list

    def reconnect_vowifi(self, device_id):
        self.reconnects.append(device_id)


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bot = Bot.__new__(Bot)
        self.bot.storage = Storage(os.path.join(self.tmp.name, "bot.db"))
        self.bot.telegram = FakeTelegram()
        self.bot.vohive = FakeVoHive()
        self.bot.state = FakeState()
        self.bot.default_country_code = "1"
        self.bot.default_device_id = "dev1"
        self.bot.allowed_chat_ids = {123}
        self.bot.allowed_user_ids = {123}
        self.bot.health_alert_grace_seconds = 300
        self.bot.auto_reconnect_grace_seconds = 300
        self.bot.auto_reconnect_cooldown_seconds = 1800

    def tearDown(self):
        self.bot.storage.close()
        self.tmp.cleanup()

    def test_send_and_delivery_update(self):
        self.bot.send_sms_reply(123, "7810000000", "hello")
        pending = self.bot.storage.pending_outbound()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["message_id"], "m1")
        self.bot.poll_delivery()
        self.assertEqual(self.bot.storage.pending_outbound(), [])
        self.assertIn("已送达", self.bot.telegram.edited[0][2])

    def test_failed_delivery_has_retry_button(self):
        self.bot.send_sms_reply(123, "7810000000", "hello")
        self.bot.vohive.delivery = {
            "status": "failed", "delivery": {"state": "failed", "reason": "carrier rejected"}
        }
        self.bot.poll_delivery()
        markup = self.bot.telegram.edited[0][3]
        self.assertEqual(markup["inline_keyboard"][0][0]["text"], "重新发送")

    def test_tunnel_rebuild_gets_five_minute_grace(self):
        self.bot.vohive.device_list = [{
            "id": "dev1", "running": True, "healthy": True, "control_online": True,
            "sms_enabled": False, "vowifi_enabled": True,
            "vowifi_runtime": {"tunnel_ready": False, "ims_ready": False, "sms_ready": False},
            "modem": {},
        }]
        for _ in range(3):
            self.bot.poll_health()
        self.assertEqual(self.bot.vohive.reconnects, [])
        self.assertEqual(self.bot.telegram.sent, [])
        self.bot.state.data["health"]["dev1"]["degraded_since"] = int(time.time()) - 301
        self.bot.poll_health()
        self.assertEqual(self.bot.vohive.reconnects, ["dev1"])
        self.assertTrue(any("设备持续异常" in item[1] for item in self.bot.telegram.sent))

    def test_ims_retry_never_forces_tunnel_reconnect(self):
        self.bot.vohive.device_list = [{
            "id": "dev1", "running": True, "healthy": True, "control_online": True,
            "sms_enabled": False, "vowifi_enabled": True,
            "vowifi_runtime": {"tunnel_ready": True, "ims_ready": False, "sms_ready": False},
            "modem": {},
        }]
        self.bot.poll_health()
        self.bot.state.data["health"]["dev1"]["degraded_since"] = int(time.time()) - 900
        self.bot.poll_health()
        self.assertEqual(self.bot.vohive.reconnects, [])

    def test_due_schedule_executes(self):
        task_id = self.bot.storage.add_schedule(1, "+17810000000", "scheduled", "dev1", 123)
        self.bot.poll_automations()
        row = self.bot.storage.row("SELECT * FROM scheduled_sms WHERE id=?", (task_id,))
        self.assertEqual(row["status"], "sent")
        self.assertTrue(any("定时短信已提交" in item[1] for item in self.bot.telegram.sent))


if __name__ == "__main__":
    unittest.main()
