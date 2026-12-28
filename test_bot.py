import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bot import TrainerBot, get_timezone, parse_slot
from storage import Storage, BookingError


class FakeTelegram:
    def __init__(self):
        self.messages = []

    def send(self, chat_id, text, buttons=None):
        self.messages.append((chat_id, text, buttons))

    def call(self, method, **params):
        return True


class BookingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Storage(Path(self.temp.name) / "schedule.sqlite3")
        self.now = int(time.time())
        self.slot = self.store.add_slot(self.now + 3600, 60, "Тренировка")

    def tearDown(self):
        self.temp.cleanup()

    def test_owner_single(self):
        self.assertTrue(self.store.claim(10))
        self.assertFalse(self.store.claim(20))
        self.assertEqual(self.store.owner(), 10)

    def test_booking_and_cancel(self):
        row = self.store.book(self.slot, 11, "Клиент")
        self.assertEqual(row["client_id"], 11)
        self.assertEqual(len(self.store.list_slots("free")[0]), 0)
        self.assertEqual(len(self.store.list_slots("mine", 11)[0]), 1)
        with self.assertRaises(BookingError):
            self.store.book(self.slot, 12, "Другой")
        with self.assertRaises(BookingError):
            self.store.cancel_booking(self.slot, 12)
        self.store.cancel_booking(self.slot, 11)
        self.assertEqual(len(self.store.list_slots("free")[0]), 1)

    def test_concurrent_booking(self):
        def task(user):
            try:
                self.store.book(self.slot, user, str(user))
                return True
            except BookingError:
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            result = list(pool.map(task, range(1, 9)))
        self.assertEqual(sum(result), 1)

    def test_cancel_slot(self):
        self.store.book(self.slot, 11, "Клиент")
        cancelled = self.store.cancel_slot(self.slot)
        self.assertEqual(cancelled["client_id"], 11)
        self.assertEqual(len(self.store.list_slots("mine", 11)[0]), 0)
        with self.assertRaises(BookingError):
            self.store.book(self.slot, 12, "Другой")

    def test_overlap_and_past(self):
        with self.assertRaises(BookingError):
            self.store.add_slot(self.now + 3700, 30, "Пересечение")
        with self.assertRaises(BookingError):
            self.store.add_slot(self.now - 10, 30, "Прошлое")
        self.store.add_slot(self.now + 7200, 30, "Без пересечения")
        self.assertEqual(len(self.store.list_slots("all")[0]), 2)

    def test_concurrent_slot_creation(self):
        starts = self.now + 10800
        def add(minutes):
            try:
                self.store.add_slot(starts, minutes, "Новая")
                return True
            except BookingError:
                return False
        with ThreadPoolExecutor(max_workers=4) as pool:
            result = list(pool.map(add, (30, 45, 60, 90)))
        self.assertEqual(sum(result), 1)

    def test_public_calendar_no_private_client_data(self):
        from datetime import datetime
        api = FakeTelegram()
        self.store.claim(10)
        self.store.book(self.slot, 11, "Приватное имя")
        tz = get_timezone("Europe/Moscow")
        day = datetime.fromtimestamp(self.now + 3600, tz).date().isoformat()
        bot = TrainerBot(api, self.store, tz, "Europe/Moscow")
        bot.calendar(12, 12)
        self.assertTrue(any("Расписание тренера" in x[1] for x in api.messages))
        bot.show_day(12, 12, day)
        self.assertIn("Занято", api.messages[-1][1])
        self.assertNotIn("Приватное имя", api.messages[-1][1])
        bot.show_day(11, 11, day)
        self.assertIn("Моя запись", api.messages[-1][1])

    def test_button_creation_and_role(self):
        from datetime import datetime, timedelta, time as walltime
        api = FakeTelegram()
        self.store.claim(10)
        tz = get_timezone("Europe/Moscow")
        bot = TrainerBot(api, self.store, tz, "Europe/Moscow")
        day = bot.today() + timedelta(days=2)
        start = int(datetime.combine(day, walltime(18, 0), tz).timestamp())
        cb = {"id": "test", "from": {"id": 11}, "message": {"chat": {"id": 11, "type": "private"}}}
        bot.handle({"callback_query": {**cb, "data": f"addsave:{start}:60"}})
        self.assertIn("тренеру", api.messages[-1][1])
        cb["from"]["id"] = 10
        cb["message"]["chat"]["id"] = 10
        bot.handle({"callback_query": {**cb, "data": f"addsave:{start}:60"}})
        self.assertIn("Тренировка добавлена", api.messages[-1][1])
        bot.handle({"callback_query": {**cb, "data": f"addsave:{start}:60"}})
        self.assertIn("уже есть тренировка", api.messages[-1][1])

    def test_auto_slots_trainer_and_client(self):
        from datetime import timedelta
        api = FakeTelegram()
        self.store.claim(10)
        tz = get_timezone("Europe/Moscow")
        bot = TrainerBot(api, self.store, tz, "Europe/Moscow")
        day = bot.today() + timedelta(days=3)
        bot.ensure_day(day)
        bot.ensure_day(day)
        rows, more = self.store.day_slots(*bot.day_bounds(day), limit=20)
        self.assertEqual(len(rows), 14)
        self.assertFalse(more)
        self.store.book(rows[0]["id"], 10, "Тренер")
        self.store.book(rows[1]["id"], 11, "Клиент")
        with self.assertRaises(BookingError):
            self.store.book(rows[0]["id"], 11, "Клиент")
        bot.show_day(10, 10, day.isoformat())
        self.assertIn("Моя запись", api.messages[-1][1])
        self.assertIn("Занято", api.messages[-1][1])
        self.store.cancel_slot(rows[2]["id"])
        bot.ensure_day(day)
        active, _ = self.store.day_slots(*bot.day_bounds(day), limit=20)
        self.assertEqual(len(active), 13)

    def test_auto_slots_respect_existing_overlap(self):
        from datetime import datetime, timedelta, time as walltime
        bot = TrainerBot(FakeTelegram(), self.store, get_timezone("Europe/Moscow"), "Europe/Moscow")
        day = bot.today() + timedelta(days=4)
        start = int(datetime.combine(day, walltime(8, 30), bot.tz).timestamp())
        self.store.add_slot(start, 90, "Ручной слот")
        bot.ensure_day(day)
        rows, _ = self.store.day_slots(*bot.day_bounds(day), limit=30)
        for previous, current in zip(rows, rows[1:]):
            self.assertLessEqual(previous["starts_at"] + previous["duration"] * 60, current["starts_at"])
        self.assertTrue(any(row["title"] == "Ручной слот" for row in rows))

    def test_persistence(self):
        self.store.book(self.slot, 33, "Анна")
        reopened = Storage(self.store.path)
        self.assertEqual(reopened.get(self.slot)["client_id"], 33)

    def test_parse(self):
        start, duration, name = parse_slot("30.12.2026 18:00 60 Тренировка", get_timezone("Europe/Moscow"))
        self.assertIsInstance(start, int)
        self.assertEqual((duration, name), (60, "Тренировка"))
        with self.assertRaises(BookingError):
            parse_slot("incorrect", get_timezone("Europe/Moscow"))

    def test_callback_admin_guard_and_notifications(self):
        api = FakeTelegram()
        self.store.claim(10)
        bot = TrainerBot(api, self.store, get_timezone("Europe/Moscow"), "Europe/Moscow")
        cb = {"id": "1", "from": {"id": 11, "first_name": "Анна"}, "message": {"chat": {"id": 11, "type": "private"}}}
        bot.handle({"callback_query": {**cb, "data": f"do:del:{self.slot}"}})
        self.assertEqual(self.store.get(self.slot)["cancelled"], 0)
        bot.handle({"callback_query": {**cb, "data": f"do:book:{self.slot}"}})
        self.assertEqual(self.store.get(self.slot)["client_id"], 11)
        self.assertTrue(any(chat_id == 10 and "Новая запись" in text for chat_id, text, _ in api.messages))
        bot.handle({"callback_query": {**cb, "data": f"do:cancel:{self.slot}"}})
        self.assertIsNone(self.store.get(self.slot)["client_id"])


if __name__ == "__main__":
    unittest.main()
