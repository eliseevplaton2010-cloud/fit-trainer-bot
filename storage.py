import sqlite3
import time
from pathlib import Path


class BookingError(Exception):
    pass


class Storage:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS slots (
                    id INTEGER PRIMARY KEY,
                    starts_at INTEGER NOT NULL,
                    duration INTEGER NOT NULL CHECK(duration BETWEEN 15 AND 180),
                    title TEXT NOT NULL,
                    client_id INTEGER,
                    client_name TEXT,
                    cancelled INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS slots_start_idx ON slots(starts_at);
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def owner(self):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key='trainer_id'").fetchone()
            return int(row["value"]) if row else None

    def claim(self, user_id):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM settings WHERE key='trainer_id'").fetchone()
            if row:
                return False
            db.execute("INSERT INTO settings VALUES('trainer_id', ?)", (str(user_id),))
            return True

    def add_slot(self, starts_at, duration, title, now=None):
        now = int(time.time()) if now is None else now
        if starts_at <= now:
            raise BookingError("Нельзя добавлять тренировку в прошлом.")
        if not 15 <= duration <= 180:
            raise BookingError("Длительность должна быть от 15 до 180 минут.")
        if not title.strip() or len(title) > 80:
            raise BookingError("Название должно содержать от 1 до 80 символов.")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            overlap = db.execute("""
                SELECT id FROM slots WHERE cancelled=0
                AND starts_at < ? AND starts_at + duration * 60 > ?
            """, (starts_at + duration * 60, starts_at)).fetchone()
            if overlap:
                raise BookingError("В это время уже есть тренировка.")
            cur = db.execute("INSERT INTO slots(starts_at,duration,title) VALUES(?,?,?)",
                             (starts_at, duration, title.strip()))
            return cur.lastrowid

    def list_slots(self, kind, user_id=None, page=0, limit=8, now=None):
        now = int(time.time()) if now is None else now
        condition = "cancelled=0 AND starts_at > ?"
        params = [now]
        if kind == "free":
            condition += " AND client_id IS NULL"
        elif kind == "mine":
            condition += " AND client_id=?"
            params.append(user_id)
        elif kind != "all":
            raise ValueError("Unknown list type")
        with self.connect() as db:
            params += [limit + 1, page * limit]
            rows = db.execute(f"SELECT * FROM slots WHERE {condition} ORDER BY starts_at,id LIMIT ? OFFSET ?", params).fetchall()
            return rows[:limit], len(rows) > limit

    def ensure_slots(self, intervals, now=None):
        now = int(time.time()) if now is None else now
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for starts_at, duration in intervals:
                if starts_at <= now:
                    continue
                ends_at = starts_at + duration * 60
                overlap = db.execute("""
                    SELECT id FROM slots WHERE starts_at < ?
                    AND starts_at + duration * 60 > ?
                """, (ends_at, starts_at)).fetchone()
                if not overlap:
                    db.execute("""
                        INSERT INTO slots(starts_at,duration,title) VALUES(?,?,?)
                    """, (starts_at, duration, "Персональная тренировка"))

    def day_slots(self, start, end, page=0, limit=8, now=None):
        now = int(time.time()) if now is None else now
        with self.connect() as db:
            rows = db.execute("""
                SELECT * FROM slots WHERE cancelled=0 AND starts_at>=?
                AND starts_at<? AND starts_at>? ORDER BY starts_at,id LIMIT ? OFFSET ?
            """, (start, end, now, limit + 1, page * limit)).fetchall()
            return rows[:limit], len(rows) > limit

    def occupied_between(self, start, end):
        with self.connect() as db:
            return db.execute("""
                SELECT starts_at, duration FROM slots WHERE cancelled=0
                AND starts_at<? AND starts_at + duration*60>?
            """, (end, start)).fetchall()

    def day_counts(self, start, end, now=None):
        now = int(time.time()) if now is None else now
        with self.connect() as db:
            row = db.execute("""
                SELECT COUNT(*) AS total,
                COUNT(CASE WHEN client_id IS NULL THEN 1 END) AS free
                FROM slots WHERE cancelled=0 AND starts_at>=?
                AND starts_at<? AND starts_at>?
            """, (start, end, now)).fetchone()
            return row["total"], row["free"]

    def get(self, slot_id):
        with self.connect() as db:
            return db.execute("SELECT * FROM slots WHERE id=?", (slot_id,)).fetchone()

    def book(self, slot_id, user_id, name, now=None):
        now = int(time.time()) if now is None else now
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute("""
                UPDATE slots SET client_id=?,client_name=?
                WHERE id=? AND cancelled=0 AND client_id IS NULL AND starts_at>?
            """, (user_id, name[:100], slot_id, now))
            if cur.rowcount != 1:
                raise BookingError("Это время уже занято или недоступно.")
            return db.execute("SELECT * FROM slots WHERE id=?", (slot_id,)).fetchone()

    def cancel_booking(self, slot_id, user_id, now=None):
        now = int(time.time()) if now is None else now
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT * FROM slots WHERE id=? AND client_id=? AND cancelled=0 AND starts_at>?
            """, (slot_id, user_id, now)).fetchone()
            if not row:
                raise BookingError("Запись не найдена или тренировка уже началась.")
            db.execute("UPDATE slots SET client_id=NULL,client_name=NULL WHERE id=?", (slot_id,))
            return row

    def cancel_slot(self, slot_id, now=None):
        now = int(time.time()) if now is None else now
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM slots WHERE id=? AND cancelled=0 AND starts_at>?",
                             (slot_id, now)).fetchone()
            if not row:
                raise BookingError("Тренировка уже недоступна.")
            db.execute("UPDATE slots SET cancelled=1 WHERE id=?", (slot_id,))
            return row
