"""SQLite storage: the launcher channel, each day's launcher message, its pods and who signed up."""
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS launchers (id INTEGER PRIMARY KEY, channel_id INTEGER, message_id INTEGER, day TEXT UNIQUE,
                                      done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS pods (id INTEGER PRIMARY KEY, launcher_id INTEGER, name TEXT, emoji TEXT, fmt TEXT,
                                 role TEXT, start_ts INTEGER, thread_id INTEGER, lobby_sent INTEGER DEFAULT 0,
                                 closed INTEGER DEFAULT 0, created_by INTEGER, session TEXT);
CREATE TABLE IF NOT EXISTS signups (pod_id INTEGER, user_id INTEGER, joined_ts REAL, PRIMARY KEY (pod_id, user_id));
CREATE TABLE IF NOT EXISTS plans (id INTEGER PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE, emoji TEXT, time TEXT,
                                  fmt TEXT, role TEXT, days TEXT);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def _x(self, sql, *args):
        cur = self.db.execute(sql, args)
        self.db.commit()
        return cur

    # settings
    def get(self, key, default=None):
        row = self._x("SELECT value FROM settings WHERE key = ?", key).fetchone()
        return row["value"] if row else default

    def set(self, key, value):
        self._x("INSERT OR REPLACE INTO settings VALUES (?, ?)", key, str(value))

    # launchers
    def launcher_for(self, day):
        return self._x("SELECT * FROM launchers WHERE day = ?", day).fetchone()

    def launcher(self, launcher_id):
        return self._x("SELECT * FROM launchers WHERE id = ?", launcher_id).fetchone()

    def add_launcher(self, day, channel_id):
        return self._x("INSERT INTO launchers (day, channel_id) VALUES (?, ?)", day, channel_id).lastrowid

    def set_message(self, launcher_id, message_id):
        self._x("UPDATE launchers SET message_id = ? WHERE id = ?", message_id, launcher_id)

    def open_launchers(self):
        return self._x("SELECT * FROM launchers WHERE done = 0 ORDER BY day").fetchall()

    def finish_launcher(self, launcher_id, done=1):
        self._x("UPDATE launchers SET done = ? WHERE id = ?", done, launcher_id)

    # pods
    def add_pod(self, launcher_id, name, emoji, fmt, role, start_ts, created_by=None, session=None):
        return self._x("INSERT INTO pods (launcher_id, name, emoji, fmt, role, start_ts, created_by, session) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", launcher_id, name, emoji, fmt, role, int(start_ts),
                       created_by, session).lastrowid

    def pod(self, pod_id):
        return self._x("SELECT * FROM pods WHERE id = ?", pod_id).fetchone()

    def pods(self, launcher_id):
        return self._x("SELECT * FROM pods WHERE launcher_id = ? ORDER BY start_ts, id", launcher_id).fetchall()

    def update_pod(self, pod_id, **fields):
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE pods SET {sets} WHERE id = ?", *fields.values(), pod_id)

    def delete_pod(self, pod_id):
        self._x("DELETE FROM signups WHERE pod_id = ?", pod_id)
        self._x("DELETE FROM pods WHERE id = ?", pod_id)

    # the recurring schedule (seeded once from config.toml, then edited with /schedule)
    def plans(self):
        return self._x("SELECT * FROM plans ORDER BY time, name").fetchall()

    def plan(self, name):
        return self._x("SELECT * FROM plans WHERE name = ?", name.strip()).fetchone()

    def add_plan(self, name, emoji, time_, fmt, role, days):
        self._x("INSERT INTO plans (name, emoji, time, fmt, role, days) VALUES (?, ?, ?, ?, ?, ?)",
                name, emoji, time_, fmt, role, days)

    def update_plan(self, plan_id, **fields):
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE plans SET {sets} WHERE id = ?", *fields.values(), plan_id)

    def delete_plan(self, plan_id):
        self._x("DELETE FROM plans WHERE id = ?", plan_id)

    # sign-ups
    def players(self, pod_id):
        return [r["user_id"] for r in self._x("SELECT user_id FROM signups WHERE pod_id = ? ORDER BY joined_ts",
                                               pod_id)]

    def join(self, pod_id, user_id):
        return self._x("INSERT OR IGNORE INTO signups VALUES (?, ?, ?)", pod_id, user_id, time.time()).rowcount == 1

    def leave(self, pod_id, user_id):
        return self._x("DELETE FROM signups WHERE pod_id = ? AND user_id = ?", pod_id, user_id).rowcount == 1
