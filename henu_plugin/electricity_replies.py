"""Private journal of QQ replies promised after the model's turn ends."""
import asyncio
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import stat

from campus_core.electricity_meter import MeterAddress
from henu_plugin.electricity_errors import failure


def journal_busy(exc):
    code = getattr(exc, "sqlite_errorcode", 0)
    return isinstance(exc, sqlite3.OperationalError) and (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


async def retry_journal(operation, *args):
    delay = 1
    while True:
        try:
            return await asyncio.to_thread(operation, *args)
        except sqlite3.OperationalError as exc:
            if not journal_busy(exc):
                raise
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


def _decode_pending(scope, address, bot, sender, result):
    scope, bot, sender = (value.decode("utf-8") for value in (scope, bot, sender))
    if not all(value.strip() for value in (scope, bot, sender)):
        raise ValueError("missing reply route")
    address = MeterAddress(**json.loads(address))
    if not all(isinstance(value, str) and value.strip() for value in (address.place, address.number)):
        raise ValueError("invalid reply room")
    if (address.meter not in (None, "aircon", "lighting", "both")
            or any(value is not None and not isinstance(value, str)
                   for value in (address.building_number, address.floor, address.campus))):
        raise ValueError("invalid reply meter or scope")
    if result is None:
        return scope, address, (bot, sender), None
    result = json.loads(result)
    if not isinstance(result, dict):
        raise ValueError("invalid reply result")
    message = result.get("reply_text") or result.get("msg")
    reads, choices = result.get("_meter_reads", []), result.get("candidates", [])
    if (not isinstance(message, str) or not message.strip()
            or not isinstance(reads, list) or any(not isinstance(read, str) or not read for read in reads)
            or not isinstance(choices, list)
            or any(not isinstance(choice, dict) or not isinstance(choice.get("command_text"), str)
                   for choice in choices)):
        raise ValueError("invalid reply result")
    return scope, address, (bot, sender), result


class PendingReplies:
    def __init__(self, context_path):
        self.path = Path(f"{context_path}.queue.sqlite3")

    @contextmanager
    def connect(self):
        # The file contains private reply routes and rooms. Set its mode before SQLite opens it.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise PermissionError("invalid reply journal owner or type")
            if info.st_mode & 0o077:
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        db = sqlite3.connect(self.path, timeout=0.1)
        try:
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, address TEXT NOT NULL,
                    bot TEXT NOT NULL, sender TEXT NOT NULL, result TEXT)""")
                db.execute("""CREATE TABLE IF NOT EXISTS delivered (
                    receipt TEXT PRIMARY KEY, finished INTEGER NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS quarantined_replies (
                    id INTEGER PRIMARY KEY, feedback TEXT NOT NULL)""")
                yield db
        finally:
            db.close()

    def add(self, scope, address, target):
        with self.connect() as db:
            return db.execute("INSERT INTO replies(scope,address,bot,sender) VALUES (?,?,?,?)",
                              (scope, json.dumps(asdict(address)), *target)).lastrowid

    def remember(self, ticket, result):
        with self.connect() as db:
            db.execute("UPDATE replies SET result=? WHERE id=?", (json.dumps(result, ensure_ascii=False), ticket))

    def already_delivered(self, receipt):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM delivered WHERE receipt=?", (receipt,)).fetchone() is not None

    def remove(self, ticket, receipt=None):
        with self.connect() as db:
            if receipt:
                db.execute("INSERT OR IGNORE INTO delivered VALUES (?,unixepoch())", (receipt,))
                db.execute("DELETE FROM delivered WHERE finished < unixepoch()-86400")
            db.execute("DELETE FROM replies WHERE id=?", (ticket,))

    def pending(self):
        if not self.path.exists():
            return []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            candidates = db.execute("""SELECT id, CAST(scope AS BLOB), CAST(address AS BLOB),
                CAST(bot AS BLOB), CAST(sender AS BLOB), CAST(result AS BLOB) FROM replies
                WHERE id NOT IN (SELECT id FROM quarantined_replies) ORDER BY id""").fetchall()
            pending, seen = [], set()
            for ticket, scope, address, bot, sender, result in candidates:
                try:
                    row = _decode_pending(scope, address, bot, sender, result)
                except (ValueError, TypeError, AttributeError, RecursionError) as exc:
                    feedback = failure(exc, ticket=ticket)["feedback_id"]
                    db.execute("INSERT INTO quarantined_replies VALUES (?,?)", (ticket, feedback))
                    continue
                # Earlier tickets lack read IDs. A full successful reply also
                # contains the resolved floor, room and meter.
                completed = row[3] and row[3].get("success") and row[3].get("reply_text")
                key = (scope, bot, sender, result, None if completed else address)
                if key in seen:
                    db.execute("DELETE FROM replies WHERE id=?", (ticket,))
                    continue
                pending.append((ticket, *row))
                seen.add(key)
            return pending
