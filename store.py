"""SQLite storage: the launcher channel, each day's launcher message, its pods and who signed up, the matches
played, uploaded Draftmancer logs and players' profiles."""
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
CREATE TABLE IF NOT EXISTS entrants (pod_id INTEGER, user_id INTEGER, seat INTEGER, team INTEGER,
                                     dropped INTEGER DEFAULT 0, PRIMARY KEY (pod_id, user_id));
CREATE TABLE IF NOT EXISTS matches (id INTEGER PRIMARY KEY, pod_id INTEGER, round INTEGER, a INTEGER, b INTEGER,
                                    a_wins INTEGER, b_wins INTEGER, reported_by INTEGER);
CREATE TABLE IF NOT EXISTS rounds (pod_id INTEGER, round INTEGER, message_id INTEGER, PRIMARY KEY (pod_id, round));
CREATE TABLE IF NOT EXISTS logs (pod_id INTEGER PRIMARY KEY, json TEXT, uploaded_by INTEGER, ts REAL);
CREATE TABLE IF NOT EXISTS profiles (user_id INTEGER PRIMARY KEY, display TEXT, arena TEXT, draftmancer TEXT,
                                     site_name TEXT);
"""
# columns added after the first release (ALTER TABLE for databases made before them)
ADDED = {"pods": {"stage": "TEXT DEFAULT ''", "pairing": "TEXT", "round": "INTEGER DEFAULT 0", "slug": "TEXT",
                  "host": "INTEGER"},
         "entrants": {"colours": "TEXT"}, "profiles": {"dms": "INTEGER DEFAULT 1"}}


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for table, cols in ADDED.items():
            have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for col, kind in cols.items():
                if col not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
        self.db.commit()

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

    def all_pods(self):
        return self._x("SELECT * FROM pods ORDER BY start_ts, id").fetchall()

    def pod_by_thread(self, thread_id):
        return self._x("SELECT * FROM pods WHERE thread_id = ?", thread_id).fetchone()

    def update_pod(self, pod_id, **fields):
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE pods SET {sets} WHERE id = ?", *fields.values(), pod_id)

    def delete_pod(self, pod_id):
        for table in ("signups", "entrants", "matches", "rounds", "logs"):
            self._x(f"DELETE FROM {table} WHERE pod_id = ?", pod_id)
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

    # the event: who plays, their matches
    def add_entrant(self, pod_id, user_id, seat=None, team=None):
        self._x("INSERT OR REPLACE INTO entrants (pod_id, user_id, seat, team) VALUES (?, ?, ?, ?)",
                pod_id, user_id, seat, team)

    def entrants(self, pod_id):
        return self._x("SELECT * FROM entrants WHERE pod_id = ? ORDER BY seat, rowid", pod_id).fetchall()

    def set_colours(self, pod_id, user_id, colours):
        return self._x("UPDATE entrants SET colours = ? WHERE pod_id = ? AND user_id = ?",
                       colours, pod_id, user_id).rowcount

    def drop(self, pod_id, user_id):
        return self._x("UPDATE entrants SET dropped = 1 WHERE pod_id = ? AND user_id = ?", pod_id, user_id).rowcount

    def add_match(self, pod_id, round_, a, b, a_wins=None, b_wins=None):
        return self._x("INSERT INTO matches (pod_id, round, a, b, a_wins, b_wins) VALUES (?, ?, ?, ?, ?, ?)",
                       pod_id, round_, a, b, a_wins, b_wins).lastrowid

    def match(self, match_id):
        return self._x("SELECT * FROM matches WHERE id = ?", match_id).fetchone()

    def matches(self, pod_id, round_=None):
        if round_ is None:
            return self._x("SELECT * FROM matches WHERE pod_id = ? ORDER BY round, id", pod_id).fetchall()
        return self._x("SELECT * FROM matches WHERE pod_id = ? AND round = ? ORDER BY id", pod_id, round_).fetchall()

    def report(self, match_id, a_wins, b_wins, by):
        self._x("UPDATE matches SET a_wins = ?, b_wins = ?, reported_by = ? WHERE id = ?", a_wins, b_wins, by, match_id)

    def set_round_message(self, pod_id, round_, message_id):
        self._x("INSERT OR REPLACE INTO rounds VALUES (?, ?, ?)", pod_id, round_, message_id)

    def round_message(self, pod_id, round_):
        row = self._x("SELECT message_id FROM rounds WHERE pod_id = ? AND round = ?", pod_id, round_).fetchone()
        return row["message_id"] if row else None

    # Draftmancer logs
    def set_log(self, pod_id, raw, by):
        self._x("INSERT OR REPLACE INTO logs VALUES (?, ?, ?, ?)", pod_id, raw, by, time.time())

    def log(self, pod_id):
        row = self._x("SELECT json FROM logs WHERE pod_id = ?", pod_id).fetchone()
        return row["json"] if row else None

    # profiles: display name (kept up to date), Arena and Draftmancer names, name on the site
    def seen(self, user_id, display):
        self._x("INSERT INTO profiles (user_id, display) VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET display = ?",
                user_id, display, display)

    def profile(self, user_id):
        return self._x("SELECT * FROM profiles WHERE user_id = ?", user_id).fetchone()

    def profiles(self):
        return {r["user_id"]: r for r in self._x("SELECT * FROM profiles")}

    def set_profile(self, user_id, **fields):
        self._x("INSERT OR IGNORE INTO profiles (user_id) VALUES (?)", user_id)
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE profiles SET {sets} WHERE user_id = ?", *fields.values(), user_id)
