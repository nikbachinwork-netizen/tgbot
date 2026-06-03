import os
import sqlite3

DB_PATH = os.environ.get("DB_PATH", "reputation.db")
STARTING_REPUTATION = 50


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reputation (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                rep INTEGER NOT NULL DEFAULT 50
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS used_questions (
                question_id INTEGER PRIMARY KEY
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS prayers (
                user_id   INTEGER PRIMARY KEY,
                username  TEXT,
                full_name TEXT,
                count     INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id   INTEGER NOT NULL,
                user_id   INTEGER,
                full_name TEXT,
                text      TEXT,
                ts        INTEGER NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages (chat_id, ts)")
        conn.commit()


def save_message(chat_id: int, user_id: int, full_name: str, text: str, ts: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO messages (chat_id, user_id, full_name, text, ts) VALUES (?, ?, ?, ?, ?)",
            (chat_id, user_id, full_name, text, ts),
        )
        conn.commit()


def get_messages_for_range(chat_id: int, ts_from: int, ts_to: int) -> list[tuple]:
    """Возвращает (full_name, text) за указанный диапазон unix-timestamp."""
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT full_name, text FROM messages WHERE chat_id = ? AND ts >= ? AND ts < ? ORDER BY ts",
            (chat_id, ts_from, ts_to),
        ).fetchall()


def count_messages_for_range(chat_id: int, ts_from: int, ts_to: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE chat_id = ? AND ts >= ? AND ts < ?",
            (chat_id, ts_from, ts_to),
        ).fetchone()
        return row[0] if row else 0


def increment_prayer(user_id: int, username: str, full_name: str) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO prayers (user_id, username, full_name, count)
            VALUES (?, ?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                username  = excluded.username,
                full_name = excluded.full_name,
                count     = count + 1
        """, (user_id, username, full_name))
        conn.commit()
        return conn.execute("SELECT count FROM prayers WHERE user_id = ?", (user_id,)).fetchone()[0]


def get_prayer_top(limit: int = 10) -> list[tuple]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT full_name, username, count FROM prayers ORDER BY count DESC LIMIT ?",
            (limit,)
        ).fetchall()


def register_user(user_id: int, username: str, full_name: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO reputation (user_id, username, full_name, rep)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username  = excluded.username,
                full_name = excluded.full_name
        """, (user_id, username, full_name, STARTING_REPUTATION))
        conn.commit()


def get_user_by_username(username: str) -> tuple | None:
    """Возвращает (user_id, username, full_name) по username или None."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT user_id, username, full_name FROM reputation WHERE LOWER(username) = LOWER(?)",
            (username.lstrip("@"),)
        ).fetchone()
        return row


def get_prayer_total() -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT SUM(count) FROM prayers").fetchone()
        return row[0] or 0


def get_used_question_ids() -> set[int]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT question_id FROM used_questions").fetchall()
        return {r[0] for r in rows}


def mark_question_used(question_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR IGNORE INTO used_questions (question_id) VALUES (?)", (question_id,))
        conn.commit()


def reset_used_questions() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM used_questions")
        conn.commit()


def get_reputation(user_id: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT rep FROM reputation WHERE user_id = ?", (user_id,)).fetchone()
        return row[0] if row else STARTING_REPUTATION


def change_reputation(user_id: int, username: str, full_name: str, delta: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO reputation (user_id, username, full_name, rep)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name,
                rep = rep + ?
        """, (user_id, username, full_name, STARTING_REPUTATION + delta, delta))
        conn.commit()
        row = conn.execute("SELECT rep FROM reputation WHERE user_id = ?", (user_id,)).fetchone()
        return row[0]


def get_top(limit: int = 10) -> list[tuple]:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT full_name, username, rep FROM reputation ORDER BY rep DESC LIMIT ?",
            (limit,)
        ).fetchall()
