"""SQLite: per-user moderation records, XP, posted highlights, closed beta notes.

Message excerpts in records are encrypted at rest (Fernet, key in record.key
next to the database) and blanked after RecordExcerptDays (default 30). The
record itself — kind, time, moderator — is kept so history counts stay right.
"""
import logging
import os
import sqlite3
import time

from cryptography.fernet import Fernet, InvalidToken

from . import core

_db: sqlite3.Connection | None = None
_fernet: Fernet | None = None
_ENC_PREFIX = "enc:"
KEY_PATH = "record.key"


def _key() -> Fernet:
    """Load the encryption key, creating it on first run (0600)."""
    global _fernet
    if _fernet is None:
        path = core.config.get("RecordKeyPath", KEY_PATH)
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.write(Fernet.generate_key())
            os.chmod(path, 0o600)
            logging.info("Generated record encryption key at %s — back it up; without it stored excerpts are unreadable", path)
        with open(path, "rb") as f:
            _fernet = Fernet(f.read().strip())
    return _fernet


def _enc(text: str) -> str:
    if not text:
        return ""
    return _ENC_PREFIX + _key().encrypt(text.encode("utf-8")).decode("ascii")


def _dec(text: str) -> str:
    if not text or not text.startswith(_ENC_PREFIX):
        return text or ""
    try:
        return _key().decrypt(text[len(_ENC_PREFIX):].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return "[unreadable: wrong key]"


def get_db() -> sqlite3.Connection:
    global _db
    if _db is None:
        _db = sqlite3.connect(core.config.get("DatabasePath", "barnabus.db"))
        _db.execute("PRAGMA journal_mode=WAL")
        # Deleted rows (suggestion text, records) are overwritten on disk, not left in free pages.
        _db.execute("PRAGMA secure_delete=ON")
        _db.execute(
            """CREATE TABLE IF NOT EXISTS user_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                detail TEXT DEFAULT '',
                moderator_id INTEGER DEFAULT 0,
                ts REAL NOT NULL
            )"""
        )
        _db.execute("CREATE INDEX IF NOT EXISTS idx_user_records_user ON user_records(user_id)")
        _db.execute("CREATE TABLE IF NOT EXISTS highlights (message_id INTEGER PRIMARY KEY, ts REAL NOT NULL)")
        _db.execute(
            """CREATE TABLE IF NOT EXISTS user_xp (
                user_id INTEGER PRIMARY KEY,
                name TEXT DEFAULT '',
                xp INTEGER NOT NULL DEFAULT 0,
                level INTEGER NOT NULL DEFAULT 0,
                messages INTEGER NOT NULL DEFAULT 0,
                last_award REAL NOT NULL DEFAULT 0
            )"""
        )
        # Closed beta (wi-cb-) and open beta (wi-ob-) notes: request ID, digest and outcome only, never the text.
        _db.execute(
            """CREATE TABLE IF NOT EXISTS closed_beta_announcements (
                request_id TEXT PRIMARY KEY,
                digest TEXT NOT NULL,
                status TEXT NOT NULL,
                message_id TEXT NOT NULL DEFAULT '',
                ts REAL NOT NULL
            )"""
        )
        _create_suggestion_tables(_db)
        _db.commit()
        _migrate_plaintext(_db)
    return _db


def _create_suggestion_tables(db: sqlite3.Connection) -> None:
    """Player suggestions (suggestions.py). AUTOINCREMENT: an id is never reused,
    even after the highest row is deleted, so every reference names one suggestion."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS suggestions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_id INTEGER NULL,
            starter_message_id INTEGER NULL,
            category TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            author_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL,
            forum_id INTEGER NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            status TEXT NOT NULL,
            status_note TEXT NULL,
            merged_into INTEGER NULL,
            replies INTEGER NULL,
            replies_checked_at REAL NULL,
            refresh_attempted_at REAL NULL,
            bot_replies INTEGER NOT NULL DEFAULT 0
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_suggestions_author ON suggestions(author_id)")
    # Every forum suggestions have ever used: Translate and Highlights keep excluding them after a
    # forum switch, and when the config is cleared. Channel IDs only.
    db.execute(
        """CREATE TABLE IF NOT EXISTS suggestion_forums (
            forum_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            first_seen REAL NOT NULL
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS suggestion_votes (
            suggestion_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            PRIMARY KEY (suggestion_id, user_id)
        )"""
    )
    # A reservation id, never a rowid: a refund removes exactly the reservation it made.
    db.execute("CREATE TABLE IF NOT EXISTS suggestion_quota (reservation_id TEXT PRIMARY KEY, "
               "user_id INTEGER NOT NULL, created_at REAL NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_suggestion_quota_user ON suggestion_quota(user_id)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS suggestion_ops (
            op_id INTEGER PRIMARY KEY AUTOINCREMENT,
            op_ref TEXT NOT NULL UNIQUE,
            request_id TEXT NULL UNIQUE,
            request_digest TEXT NULL,
            kind TEXT NOT NULL,
            suggestion_id INTEGER NOT NULL,
            target_id INTEGER NULL,
            guild_id INTEGER NOT NULL,
            forum_id INTEGER NOT NULL,
            payload TEXT NOT NULL,
            steps_done TEXT NOT NULL DEFAULT '[]',
            state TEXT NOT NULL,
            result TEXT NULL,
            reply_started_at REAL NULL,
            reply_message_id INTEGER NULL,
            last_error TEXT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_suggestion_ops_state ON suggestion_ops(state, updated_at)")
    # Barnabus-owned threads seen in a suggestions forum (gateway event or sweep), checked by the orphan rule.
    # Channel IDs and the starter footer (an id and a reference, no player text) only.
    db.execute(
        """CREATE TABLE IF NOT EXISTS suggestion_orphan_candidates (
            thread_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            forum_id INTEGER NOT NULL,
            seen_at REAL NOT NULL,
            footer TEXT NULL,
            footer_read INTEGER NOT NULL DEFAULT 0,
            last_attempt_at REAL NOT NULL DEFAULT 0,
            kept INTEGER NOT NULL DEFAULT 0
        )"""
    )
    # Where the slow archived sweep of each forum continues: an archive timestamp, never a decision.
    db.execute(
        """CREATE TABLE IF NOT EXISTS suggestion_orphan_sweep (
            forum_id INTEGER PRIMARY KEY,
            cursor TEXT NULL,
            strict INTEGER NOT NULL DEFAULT 0,
            last_attempt_at REAL NOT NULL DEFAULT 0
        )"""
    )
    # Idempotent upgrade of tables made by an earlier revision: add each missing column.
    for table, column, decl in (("suggestion_orphan_candidates", "last_attempt_at", "REAL NOT NULL DEFAULT 0"),
                                ("suggestion_orphan_candidates", "kept", "INTEGER NOT NULL DEFAULT 0"),
                                ("suggestion_orphan_sweep", "last_attempt_at", "REAL NOT NULL DEFAULT 0")):
        if column not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _migrate_plaintext(db: sqlite3.Connection) -> None:
    """Encrypt any detail text written before encryption existed."""
    rows = db.execute("SELECT id, detail FROM user_records WHERE detail != '' AND detail NOT LIKE ?", (_ENC_PREFIX + "%",)).fetchall()
    for rid, detail in rows:
        db.execute("UPDATE user_records SET detail = ? WHERE id = ?", (_enc(detail), rid))
    if rows:
        db.commit()
        logging.info("Encrypted %d existing record excerpt(s)", len(rows))


def add_user_record(user_id: int, kind: str, detail: str = "", moderator_id: int = 0) -> None:
    try:
        db = get_db()
        db.execute(
            "INSERT INTO user_records (user_id, kind, detail, moderator_id, ts) VALUES (?, ?, ?, ?, ?)",
            (int(user_id), kind, _enc((detail or "")[:500]), int(moderator_id), time.time()),
        )
        db.commit()
    except Exception:
        logging.exception("Failed to add user record")


def get_user_records(user_id: int, limit: int = 25) -> list[tuple]:
    try:
        rows = get_db().execute(
            "SELECT kind, detail, moderator_id, ts FROM user_records WHERE user_id = ? ORDER BY ts DESC LIMIT ?",
            (int(user_id), limit),
        ).fetchall()
        return [(k, _dec(d), m, t) for k, d, m, t in rows]
    except Exception:
        logging.exception("Failed to read user records")
        return []


def summarize_user_record_counts(user_id: int) -> str:
    try:
        rows = get_db().execute(
            "SELECT kind, COUNT(*) FROM user_records WHERE user_id = ? GROUP BY kind ORDER BY COUNT(*) DESC",
            (int(user_id),),
        ).fetchall()
        return ", ".join(f"{n}× {kind.replace('_', ' ')}" for kind, n in rows)
    except Exception:
        logging.exception("Failed to summarize user records")
        return ""


def delete_user_data_in(conn: sqlite3.Connection, user_id: int) -> tuple[int, int]:
    """Records, notes and XP of a member, inside the caller's transaction. Returns (records, xp rows)."""
    r = conn.execute("DELETE FROM user_records WHERE user_id = ?", (int(user_id),)).rowcount
    x = conn.execute("DELETE FROM user_xp WHERE user_id = ?", (int(user_id),)).rowcount
    return r, x


def delete_user_data(user_id: int) -> tuple[int, int]:
    """Erase everything held about a member: records, notes and XP. Returns (records, xp rows).
    !forget uses suggestions.forget_member, which also covers suggestions in the same transaction."""
    db = get_db()
    r, x = delete_user_data_in(db, user_id)
    db.commit()
    return r, x


def expire_excerpts() -> int:
    """Blank message excerpts older than RecordExcerptDays. Moderator notes are not
    message content and are kept; the record's kind and time are kept for all."""
    days = int(core.config.get("RecordExcerptDays", 30))
    if days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    db = get_db()
    n = db.execute("UPDATE user_records SET detail = '' WHERE ts < ? AND detail != '' AND kind != 'note'", (cutoff,)).rowcount
    db.commit()
    if n:
        logging.info("Expired %d record excerpt(s) older than %d days", n, days)
    return n


def get_announcement(request_id: str) -> dict | None:
    """Saved claim for a beta note. Storage errors propagate: callers fail closed."""
    row = get_db().execute(
        "SELECT digest, status, message_id FROM closed_beta_announcements WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    return dict(zip(("digest", "status", "message_id"), row)) if row else None


def claim_announcement(request_id: str, digest: str) -> bool:
    """Commit an 'uncertain' claim before sending. Only the inserter may send."""
    db = get_db()
    try:
        db.execute(
            "INSERT INTO closed_beta_announcements (request_id, digest, status, ts) VALUES (?, ?, 'uncertain', ?)",
            (request_id, digest, time.time()),
        )
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return False
    except Exception:
        db.rollback()
        raise
    return True


def release_announcement(request_id: str) -> None:
    """Remove an unsent claim after Discord refused the post outright."""
    db = get_db()
    db.execute("DELETE FROM closed_beta_announcements WHERE request_id = ? AND status = 'uncertain'", (request_id,))
    db.commit()


def finish_announcement(request_id: str, message_id: str) -> None:
    """Record the posted message. Raises unless exactly this claim was updated."""
    db = get_db()
    n = db.execute(
        "UPDATE closed_beta_announcements SET status = 'posted', message_id = ?, ts = ? "
        "WHERE request_id = ? AND status = 'uncertain'",
        (message_id, time.time(), request_id),
    ).rowcount
    if n != 1:
        db.rollback()
        raise RuntimeError("Announcement claim missing")
    db.commit()
