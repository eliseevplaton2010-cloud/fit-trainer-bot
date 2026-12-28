import getpass
import hmac
import json
import logging
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, date, time as walltime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from storage import Storage, BookingError


ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("BOT_DATA_DIR", str(ROOT / "data")))
CONFIG = DATA / "config.json"
LOG = logging.getLogger("trainer-bot")
PAGE_SIZE = 16
WORK_START = 8
WORK_END = 22
DEFAULT_DURATION = 60


class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, token):
        self.url = "https://api.telegram.org/bot" + token + "/"

    def call(self, method, **params):
        payload = json.dumps(params, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(self.url + method, data=payload,
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=40) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                result = json.loads(error.read())
            except (ValueError, OSError):
                raise TelegramError(f"HTTP {error.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise TelegramError("Ошибка соединения с Telegram") from None
        if not result.get("ok"):
            raise TelegramError(f"Telegram error {result.get('error_code', 'unknown')}")
        return result["result"]

    def send(self, chat_id, text, buttons=None):
        kwargs = {"chat_id": chat_id, "text": text}
        if buttons:
            kwargs["reply_markup"] = {"inline_keyboard": buttons}
        return self.call("sendMessage", **kwargs)


def get_timezone(name):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name == "Europe/Moscow":
            return timezone(timedelta(hours=3), "MSK")
        raise ValueError(f"Неизвестный часовой пояс: {name}") from None


def parse_slot(body, tz):
    parts = body.strip().split(maxsplit=3)
    if len(parts) < 3:
        raise BookingError("Формат: /add ДД.ММ.ГГГГ ЧЧ:ММ МИНУТЫ Название")
    try:
        starts = datetime.strptime(parts[0] + " " + parts[1], "%d.%m.%Y %H:%M")
        minutes = int(parts[2])
    except ValueError:
        raise BookingError("Проверь дату, время и длительность.") from None
    title = parts[3] if len(parts) == 4 else "Персональная тренировка"
    return int(starts.replace(tzinfo=tz).timestamp()), minutes, title


def button(text, data):
    return {"text": text, "callback_data": data}


class TrainerBot:
    def __init__(self, api, store, tz, timezone_name, claim_code=None):
        self.api = api
        self.store = store
        self.tz = tz
        self.timezone_name = timezone_name
        self.claim_code = claim_code

    def format_slot(self, row):
        start = datetime.fromtimestamp(row["starts_at"], self.tz)
        end = start + timedelta(minutes=row["duration"])
        return f'{start:%d.%m.%Y} · {start:%H:%M}–{end:%H:%M} · {row["title"]}'

    def notify(self, user_id, text):
        if user_id:
            try:
                self.api.send(user_id, text)
            except TelegramError:
                LOG.warning("Не удалось доставить уведомление.")

    def menu(self, chat_id, user_id):
        rows = [[button("📅 Расписание и запись", "calendar:0")],
                [button("🗓 Мои записи", "list:mine:0")]]
        if self.store.owner() == user_id:
            rows += [[button("⚙ Управление расписанием", "managecal:0")],
                     [button("➕ Добавить время вручную", "addcal:0")]]
        self.api.send(chat_id, "Выбери действие.\nВремя — " + self.timezone_name +
                      ". При записи тренер видит твоё имя и Telegram ID.", rows)

    def today(self):
        return datetime.now(self.tz).date()

    def day_bounds(self, day):
        start = datetime.combine(day, walltime.min, self.tz)
        end = datetime.combine(day + timedelta(days=1), walltime.min, self.tz)
        return int(start.timestamp()), int(end.timestamp())

    def ensure_day(self, day):
        intervals = []
        for hour in range(WORK_START, WORK_END):
            dt = datetime.combine(day, walltime(hour), self.tz)
            intervals.append((int(dt.timestamp()), DEFAULT_DURATION))
        self.store.ensure_slots(intervals)

    def parse_day(self, value):
        try:
            day = date.fromisoformat(value)
        except ValueError:
            raise BookingError("Дата недоступна.") from None
        if not self.today() <= day <= self.today() + timedelta(days=90):
            raise BookingError("Выбери дату в ближайшие 90 дней.")
        return day

    def calendar(self, chat_id, user_id, week=0, adding=False, managing=False):
        if (adding or managing) and user_id != self.store.owner():
            raise BookingError("Доступно только тренеру.")
        week = max(0, min(week, 12))
        first = self.today() + timedelta(days=week * 7)
        keys = []
        prefix = "addday" if adding else ("manageday" if managing else "day")
        calendar_prefix = "addcal" if adding else ("managecal" if managing else "calendar")
        for offset in range(7):
            day = first + timedelta(days=offset)
            if day > self.today() + timedelta(days=90):
                break
            weekday = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"][day.weekday()]
            label = f"{weekday}, {day:%d.%m}"
            if not adding:
                self.ensure_day(day)
                total, free = self.store.day_counts(*self.day_bounds(day))
                label += f" · свободно {free} из {total}" if total else " · нет тренировок"
            keys.append([button(label, f"{prefix}:{day.isoformat()}")])
        nav = []
        if week:
            nav.append(button("‹ Неделя", f"{calendar_prefix}:{week-1}"))
        if week < 12:
            nav.append(button("Неделя ›", f"{calendar_prefix}:{week+1}"))
        if nav:
            keys.append(nav)
        keys.append([button("В меню", "menu")])
        title = "Выбери дату новой тренировки:" if adding else ("Управление расписанием. Выбери день:" if managing else "Расписание тренера. Выбери день:")
        self.api.send(chat_id, title, keys)

    def show_day(self, chat_id, user_id, day_value, page=0, managing=False):
        if managing and user_id != self.store.owner():
            raise BookingError("Доступно только тренеру.")
        day = self.parse_day(day_value)
        self.ensure_day(day)
        page = max(0, min(page, 100))
        rows, more = self.store.day_slots(*self.day_bounds(day), page=page, limit=PAGE_SIZE)
        lines = [f"Расписание на {day:%d.%m.%Y}", ""]
        keys = []
        for row in rows:
            start = datetime.fromtimestamp(row["starts_at"], self.tz)
            end = start + timedelta(minutes=row["duration"])
            if managing:
                status = (f'🔴 Записан: {row["client_name"]}' if row["client_id"] else "🟢 Свободно")
                keys.append([button(f"Закрыть {start:%H:%M}", f"confirm:del:{row['id']}")])
            elif row["client_id"] == user_id:
                status = "🟦 Моя запись"
                keys.append([button(f"Отменить {start:%H:%M}", f"confirm:cancel:{row['id']}")])
            elif row["client_id"] is None:
                status = "🟢 Свободно"
                keys.append([button(f"Записаться {start:%H:%M}", f"confirm:book:{row['id']}")])
            else:
                status = "🔴 Занято"
            lines.append(f'{start:%H:%M}–{end:%H:%M} · {row["title"]}\n{status}')
        if not rows:
            lines.append("На этот день тренер пока не добавил тренировки.")
        nav = []
        day_prefix = "manageday" if managing else "day"
        if page:
            nav.append(button("‹ Назад", f"{day_prefix}:{day.isoformat()}:{page-1}"))
        if more:
            nav.append(button("Далее ›", f"{day_prefix}:{day.isoformat()}:{page+1}"))
        if nav:
            keys.append(nav)
        keys.append([button("Выбрать другой день", "managecal:0" if managing else "calendar:0")])
        keys.append([button("В меню", "menu")])
        self.api.send(chat_id, "\n".join(lines), keys)

    def add_time(self, chat_id, user_id, value):
        if user_id != self.store.owner():
            raise BookingError("Доступно только тренеру.")
        day = self.parse_day(value)
        busy = self.store.occupied_between(*self.day_bounds(day))
        keys = []
        row = []
        now = int(time.time())
        for minutes in range(8 * 60, 22 * 60, 30):
            dt = datetime.combine(day, walltime(minutes // 60, minutes % 60), self.tz)
            timestamp = int(dt.timestamp())
            if timestamp <= now or any(b["starts_at"] < timestamp + 30 * 60 and
                                      b["starts_at"] + b["duration"] * 60 > timestamp for b in busy):
                continue
            row.append(button(f"{dt:%H:%M}", f"addtime:{day.isoformat()}:{minutes}"))
            if len(row) == 4:
                keys.append(row)
                row = []
        if row:
            keys.append(row)
        keys.append([button("Другой день", "addcal:0")])
        keys.append([button("В меню", "menu")])
        self.api.send(chat_id, f"Начало тренировки {day:%d.%m.%Y}:" if len(keys) > 2
                      else "Свободного времени на этот день нет.", keys)

    def add_duration(self, chat_id, user_id, day_value, minutes):
        if user_id != self.store.owner():
            raise BookingError("Доступно только тренеру.")
        day = self.parse_day(day_value)
        if minutes not in range(8 * 60, 22 * 60, 30):
            raise BookingError("Выбери время из списка.")
        dt = datetime.combine(day, walltime(minutes // 60, minutes % 60), self.tz)
        start = int(dt.timestamp())
        if start <= int(time.time()):
            raise BookingError("Время уже прошло.")
        keys = []
        for duration in (30, 45, 60, 90, 120):
            if minutes + duration <= 22 * 60 and not self.store.occupied_between(start, start + duration * 60):
                keys.append([button(f"{duration} мин", f"addsave:{start}:{duration}")])
        keys.append([button("Другое время", f"addday:{day.isoformat()}")])
        keys.append([button("В меню", "menu")])
        self.api.send(chat_id, f"{day:%d.%m.%Y}, {dt:%H:%M}. Выбери длительность:" if len(keys) > 2
                      else "Время уже занято. Выбери другое начало.", keys)

    def add_help(self, chat_id):
        self.api.send(chat_id, "Добавь тренировку кнопками: дата → время → длительность.",
                      [[button("➕ Выбрать дату", "addcal:0")], [button("В меню", "menu")]])

    def show_list(self, chat_id, user_id, kind, page=0):
        if kind == "all" and user_id != self.store.owner():
            raise BookingError("Эта функция доступна только тренеру.")
        page = max(0, min(page, 10000))
        rows, more = self.store.list_slots(kind, user_id, page, PAGE_SIZE)
        titles = {"free": "Свободные тренировки", "mine": "Мои записи", "all": "Расписание тренера"}
        lines = [titles[kind], ""]
        keys = []
        for i, row in enumerate(rows, start=1):
            line = f'{i}. {self.format_slot(row)}'
            if kind == "all":
                if row["client_id"]:
                    line += f'\n    Записан: {row["client_name"]} (ID {row["client_id"]})'
                else:
                    line += "\n    Свободно"
                keys.append([button(f"Отменить №{i}", f"confirm:del:{row['id']}")])
            elif kind == "mine":
                keys.append([button(f"Отменить запись №{i}", f"confirm:cancel:{row['id']}")])
            else:
                keys.append([button(f"Записаться №{i}", f"confirm:book:{row['id']}")])
            lines.append(line)
        if not rows:
            lines.append("Пока нет тренировок.")
        nav = []
        if page:
            nav.append(button("Назад", f"list:{kind}:{page-1}"))
        if more:
            nav.append(button("Далее", f"list:{kind}:{page+1}"))
        if nav:
            keys.append(nav)
        keys.append([button("В меню", "menu")])
        self.api.send(chat_id, "\n".join(lines), keys)

    def handle_message(self, msg):
        chat = msg["chat"]
        if chat.get("type") != "private":
            return
        chat_id, user_id = chat["id"], msg["from"]["id"]
        text = msg.get("text", "").strip()
        if not text:
            return
        cmd, _, body = text.partition(" ")
        cmd = cmd.split("@", 1)[0].lower()
        body = body.strip()
        if cmd in ("/start", "/help"):
            self.menu(chat_id, user_id)
        elif cmd == "/id":
            self.api.send(chat_id, f"Твой Telegram ID: {user_id}")
        elif cmd == "/trainer":
            if self.store.owner() is not None:
                self.api.send(chat_id, "Тренер уже настроен.")
            elif self.claim_code and hmac.compare_digest(body.encode("utf-8"), self.claim_code.encode("utf-8")):
                if self.store.claim(user_id):
                    self.claim_code = None
                    self.api.send(chat_id, "Ты зарегистрирован как тренер.")
                    self.menu(chat_id, user_id)
                else:
                    self.api.send(chat_id, "Тренер уже настроен.")
            else:
                self.api.send(chat_id, "Неверный код настройки.")
        elif cmd == "/slots":
            self.calendar(chat_id, user_id)
        elif cmd == "/mine":
            self.show_list(chat_id, user_id, "mine")
        elif cmd == "/schedule":
            self.calendar(chat_id, user_id)
        elif cmd == "/add":
            if self.store.owner() != user_id:
                raise BookingError("Эта команда доступна только тренеру.")
            if not body:
                self.add_help(chat_id)
                return
            slot_id = self.store.add_slot(*parse_slot(body, self.tz))
            self.api.send(chat_id, "Тренировка добавлена.\n" + self.format_slot(self.store.get(slot_id)))
        elif cmd == "/cancel":
            if self.store.owner() != user_id:
                raise BookingError("Эта команда доступна только тренеру.")
            self.show_list(chat_id, user_id, "all")
        else:
            self.api.send(chat_id, "Открой /start, чтобы выбрать действие.")

    def handle_callback(self, cb):
        self.api.call("answerCallbackQuery", callback_query_id=cb["id"])
        msg = cb.get("message", {})
        chat = msg.get("chat", {})
        if chat.get("type") != "private":
            return
        chat_id, user_id = chat["id"], cb["from"]["id"]
        data = cb.get("data", "")
        p = data.split(":")
        if data == "menu":
            self.menu(chat_id, user_id)
        elif data == "help:add" and user_id == self.store.owner():
            self.add_help(chat_id)
        elif len(p) == 2 and p[0] in ("calendar", "addcal", "managecal") and p[1].isdigit():
            self.calendar(chat_id, user_id, int(p[1]), adding=p[0] == "addcal", managing=p[0] == "managecal")
        elif len(p) in (2, 3) and p[0] in ("day", "manageday") and (len(p) == 2 or p[2].isdigit()):
            self.show_day(chat_id, user_id, p[1], int(p[2]) if len(p) == 3 else 0, managing=p[0] == "manageday")
        elif len(p) == 2 and p[0] == "addday":
            self.add_time(chat_id, user_id, p[1])
        elif len(p) == 3 and p[0] == "addtime" and p[2].isdigit():
            self.add_duration(chat_id, user_id, p[1], int(p[2]))
        elif len(p) == 3 and p[0] == "addsave" and p[1].isdigit() and p[2].isdigit():
            if user_id != self.store.owner():
                raise BookingError("Доступно только тренеру.")
            start, duration = int(p[1]), int(p[2])
            if duration not in (30, 45, 60, 90, 120):
                raise BookingError("Недопустимая длительность.")
            try:
                dt = datetime.fromtimestamp(start, self.tz)
            except (ValueError, OverflowError, OSError):
                raise BookingError("Дата недоступна.") from None
            self.parse_day(dt.date().isoformat())
            minutes = dt.hour * 60 + dt.minute
            if dt.second or minutes not in range(8 * 60, 22 * 60, 30) or minutes + duration > 22 * 60:
                raise BookingError("Недоступное время.")
            slot_id = self.store.add_slot(start, duration, "Персональная тренировка")
            self.api.send(chat_id, "✅ Тренировка добавлена.\n" + self.format_slot(self.store.get(slot_id)),
                          [[button("Добавить ещё", "addcal:0")],
                           [button("Расписание", f"day:{dt.date().isoformat()}")],
                           [button("В меню", "menu")]])
        elif len(p) == 3 and p[0] == "list" and p[1] in ("free", "mine", "all") and p[2].isdigit():
            self.show_list(chat_id, user_id, p[1], int(p[2]))
        elif len(p) == 3 and p[0] == "confirm" and p[1] in ("book", "cancel", "del") and p[2].isdigit():
            action, slot_id = p[1], int(p[2])
            row = self.store.get(slot_id)
            if not row or row["cancelled"] or row["starts_at"] <= int(time.time()):
                raise BookingError("Тренировка уже недоступна.")
            if action == "del" and user_id != self.store.owner():
                raise BookingError("Доступно только тренеру.")
            if action == "cancel" and row["client_id"] != user_id:
                raise BookingError("Это не твоя запись.")
            if action == "book" and row["client_id"] is not None:
                raise BookingError("Это время уже занято.")
            labels = {"book": "Подтвердить запись", "cancel": "Отменить запись", "del": "Отменить тренировку"}
            self.api.send(chat_id, self.format_slot(row) + "\n" + labels[action] + "?",
                          [[button("Да, подтвердить", f"do:{action}:{slot_id}")], [button("Нет", "menu")]])
        elif len(p) == 3 and p[0] == "do" and p[2].isdigit():
            action, slot_id = p[1], int(p[2])
            if action == "book":
                person = cb["from"]
                name = " ".join(x for x in (person.get("first_name"), person.get("last_name")) if x)
                row = self.store.book(slot_id, user_id, name or str(user_id))
                self.api.send(chat_id, "Ты записан!\n" + self.format_slot(row), [[button("Мои записи", "list:mine:0")], [button("В меню", "menu")]])
                self.notify(self.store.owner(), "Новая запись: " + name + "\n" + self.format_slot(row))
            elif action == "cancel":
                row = self.store.cancel_booking(slot_id, user_id)
                self.api.send(chat_id, "Запись отменена.")
                self.notify(self.store.owner(), "Клиент отменил запись:\n" + self.format_slot(row))
            elif action == "del":
                if user_id != self.store.owner():
                    raise BookingError("Доступно только тренеру.")
                row = self.store.cancel_slot(slot_id)
                self.api.send(chat_id, "Тренировка отменена.")
                self.notify(row["client_id"], "Тренер отменил твою тренировку:\n" + self.format_slot(row))

    def handle(self, update):
        if "message" in update:
            handler, obj = self.handle_message, update["message"]
            chat_id = obj.get("chat", {}).get("id")
        elif "callback_query" in update:
            handler, obj = self.handle_callback, update["callback_query"]
            chat_id = obj.get("message", {}).get("chat", {}).get("id")
        else:
            return
        try:
            handler(obj)
        except BookingError as error:
            if chat_id:
                self.api.send(chat_id, str(error), [[button("В меню", "menu")]])


def startup():
    DATA.mkdir(parents=True, exist_ok=True)
    config = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    token = os.environ.get("BOT_TOKEN") or config.get("token")
    entered = not token
    if entered:
        if not sys.stdin.isatty():
            raise ValueError("Для серверного запуска задай переменную BOT_TOKEN.")
        token = getpass.getpass("Введи токен от @BotFather (ввод скрыт): ").strip()
    if not token or ":" not in token:
        raise ValueError("Неверный формат токена Telegram.")
    api = Telegram(token)
    me = api.call("getMe")
    if entered:
        config["token"] = token
        CONFIG.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        if os.name != "nt":
            CONFIG.chmod(0o600)
    tz_name = os.environ.get("BOT_TIMEZONE") or config.get("timezone", "Europe/Moscow")
    store = Storage(DATA / "schedule.sqlite3")
    claim_code = None
    if store.owner() is None:
        claim_code = secrets.token_urlsafe(18)
        print(f"Открой @{me['username']} и отправь ему команду:")
        print(f"/trainer {claim_code}")
        print("Код одноразовый. Не отправляй его другим людям.")
    else:
        print("Тренер уже настроен.")
    print(f"Бот @{me['username']} запущен. Для остановки нажми Ctrl+C.")
    api.call("setMyCommands", commands=[
        {"command": "start", "description": "Открыть меню"},
        {"command": "slots", "description": "Свободные тренировки"},
        {"command": "mine", "description": "Мои записи"},
        {"command": "schedule", "description": "Расписание по дням"},
        {"command": "add", "description": "Добавить тренировку (тренер)"},
        {"command": "id", "description": "Мой Telegram ID"}
    ])
    bot = TrainerBot(api, store, get_timezone(tz_name), tz_name, claim_code)
    offset = None
    while True:
        try:
            args = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                args["offset"] = offset
            for update in api.call("getUpdates", **args):
                try:
                    bot.handle(update)
                except (TelegramError, KeyError, ValueError):
                    LOG.warning("Не удалось обработать обновление.")
                offset = update["update_id"] + 1
        except TelegramError:
            LOG.warning("Связь с Telegram прервана, повтор через 5 секунд.")
            time.sleep(5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        startup()
    except KeyboardInterrupt:
        print("\nБот остановлен.")
    except (ValueError, TelegramError, OSError) as exc:
        print("Не удалось запустить бота:", exc)
        sys.exit(1)
