"""Private journal of QQ replies promised after the model's turn ends."""
import asyncio
from contextlib import contextmanager
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

import httpx
from langbot_plugin.entities.io.errors import ActionCallError

from campus_core.electricity_meter import MeterAddress
from henu_plugin.electricity_errors import failure, reply_feedback_id


def journal_busy(exc):
    code = getattr(exc, "sqlite_errorcode", 0)
    return isinstance(exc, sqlite3.OperationalError) and (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def read_receipt(scope, target, result):
    reads = result.get("_meter_reads")
    return _read_receipt(scope, target, reads) if reads else None


def _read_receipt(scope, target, reads):
    return hashlib.sha256(repr((scope, target, sorted(reads))).encode()).hexdigest()


def qq_send_rejected(exc):
    if isinstance(exc, (ConnectionRefusedError, httpx.ConnectError, httpx.ConnectTimeout)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
    elif isinstance(exc, ActionCallError):
        # The QQ host adapter reports explicit HTTP rejections with this fixed
        # message. The SDK can wrap the exception type while relaying it.
        match = re.fullmatch(r"(?:ActionCallError: )*(?:ValueError: )?Failed to send private message: HTTP (\d{3})", str(exc))
        status = int(match[1]) if match else 0
    else:
        return False
    return status in {400, 401, 403, 404, 405, 413, 415, 422, 429}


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
    read_lines = result.get("_meter_read_lines")
    if read_lines is not None and (
        not isinstance(read_lines, dict) or read_lines.keys() != set(reads)
        or not isinstance(result.get("reply_text"), str)
        or any(type(index) is not int or not 0 < index < len(message.splitlines()) for index in read_lines.values())
        or len(set(read_lines.values())) != len(read_lines)
    ):
        raise ValueError("invalid meter reading lines")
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
                db.execute("""CREATE TABLE IF NOT EXISTS reply_claims (
                    receipt TEXT PRIMARY KEY, state TEXT NOT NULL, feedback TEXT,
                    created INTEGER NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS reply_receipts (
                    ticket INTEGER PRIMARY KEY, receipt TEXT NOT NULL)""")
                db.execute("CREATE INDEX IF NOT EXISTS reply_receipts_by_receipt ON reply_receipts(receipt)")
                db.execute("""CREATE TABLE IF NOT EXISTS reply_meter_claims (
                    meter_receipt TEXT PRIMARY KEY, reply_receipt TEXT NOT NULL)""")
                db.execute("CREATE INDEX IF NOT EXISTS reply_meter_claims_by_reply ON reply_meter_claims(reply_receipt)")
                db.execute("""CREATE TABLE IF NOT EXISTS reply_read_leases (
                    ticket INTEGER PRIMARY KEY, reader TEXT NOT NULL, expires INTEGER NOT NULL)""")
                if not self._read_leases_have_reader(db):
                    db.execute("BEGIN IMMEDIATE")
                    if not self._read_leases_have_reader(db):
                        # Existing leases keep their expiry and can be reclaimed
                        # after the previous Bot instance stops.
                        db.execute("ALTER TABLE reply_read_leases ADD COLUMN reader TEXT")
                    db.commit()
                yield db
        finally:
            db.close()

    def add(self, scope, address, target, reader=None):
        with self.connect() as db:
            ticket = db.execute("INSERT INTO replies(scope,address,bot,sender) VALUES (?,?,?,?)",
                                (scope, json.dumps(asdict(address)), *target)).lastrowid
            if reader is not None:
                self._claim_read(db, ticket, reader, 60)
            return ticket

    def remember(self, ticket, result):
        with self.connect() as db:
            db.execute("UPDATE replies SET result=? WHERE id=?", (json.dumps(result, ensure_ascii=False), ticket))

    def claim_reads(self, tickets, reader, seconds=60):
        """Lease an unread ticket. None means another worker already finished it."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return {ticket: self._claim_read(db, ticket, reader, seconds) for ticket in tickets}

    @staticmethod
    def _read_leases_have_reader(db):
        return any(column[1] == "reader" for column in db.execute("PRAGMA table_info(reply_read_leases)"))

    @staticmethod
    def _claim_read(db, ticket, reader, seconds):
        if not db.execute("SELECT 1 FROM replies WHERE id=? AND result IS NULL", (ticket,)).fetchone():
            return None
        return bool(db.execute("""INSERT INTO reply_read_leases(ticket,reader,expires) VALUES (?,?,unixepoch()+?)
            ON CONFLICT(ticket) DO UPDATE SET reader=excluded.reader, expires=excluded.expires
            WHERE reply_read_leases.reader=excluded.reader OR reply_read_leases.expires <= unixepoch()""",
            (ticket, reader, seconds)).rowcount)

    def release_read(self, ticket, reader):
        with self.connect() as db:
            db.execute("DELETE FROM reply_read_leases WHERE ticket=? AND reader=?", (ticket, reader))

    def claim_inline(self, scope, target, receipt, result):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._prune_finished(db)
            if self._claim_state(db, receipt) or self._has_delivery(db, receipt):
                return None
            visible = self._claim_meter_lines(db, scope, target, receipt, result)
            if visible is not None:
                db.execute("INSERT INTO reply_claims VALUES (?, 'inline', NULL, unixepoch())", (receipt,))
            return visible

    def claim_reply(self, ticket, receipt, result, reader=None, feedback=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            route = db.execute("SELECT scope, bot, sender FROM replies WHERE id=?", (ticket,)).fetchone()
            if route is None:
                return None
            lease = db.execute("SELECT reader FROM reply_read_leases WHERE ticket=?", (ticket,)).fetchone()
            if lease and lease[0] != reader:
                return None
            previous = db.execute("SELECT receipt FROM reply_receipts WHERE ticket=?", (ticket,)).fetchone()
            if previous and previous[0] != receipt:
                return None
            db.execute("INSERT OR IGNORE INTO reply_receipts VALUES (?,?)", (ticket, receipt))
            db.execute("UPDATE replies SET result=? WHERE id=?", (json.dumps(result, ensure_ascii=False), ticket))
            db.execute("DELETE FROM reply_read_leases WHERE ticket=?", (ticket,))
            state = self._claim_state(db, receipt)
            if self._has_delivery(db, receipt) or state == "inline":
                self._clear_tickets(db, receipt)
                return None
            if state:
                return None
            scope, bot, sender = route
            visible = self._claim_meter_lines(db, scope, (bot, sender), receipt, result)
            if visible is None:
                self._clear_tickets(db, receipt)
                return None
            # Persist uncertainty before entering the transport. A terminated
            # process may have handed the message to QQ without seeing its ACK.
            db.execute(
                "INSERT INTO reply_claims VALUES (?, 'uncertain', ?, unixepoch())",
                (receipt, feedback or reply_feedback_id()),
            )
            return visible

    def _claim_meter_lines(self, db, scope, target, receipt, result):
        reads = result.get("_meter_reads")
        if not reads:
            return result
        available = {}
        for read in reads:
            key = _read_receipt(scope, target, [read])
            if self._has_delivery(db, key) or self._claim_state(db, key):
                continue
            if not db.execute("SELECT 1 FROM reply_meter_claims WHERE meter_receipt=?", (key,)).fetchone():
                available[read] = key
        read_lines = result.get("_meter_read_lines")
        if read_lines is None:
            # Old tickets carry IDs for the entire reply. They can be deduplicated
            # as a whole, but they do not identify individual message lines.
            visible = result if available else None
        else:
            lines = result["reply_text"].splitlines()
            omitted = {index for read, index in read_lines.items() if read not in available}
            shown = [line for index, line in enumerate(lines) if index not in omitted]
            visible = None if len(shown) <= 1 and not available else {
                **result, "success": bool(available), "reply_text": "\n".join(shown),
            }
        db.executemany("INSERT INTO reply_meter_claims VALUES (?,?)", ((key, receipt) for key in available.values()))
        return visible

    def release_unsent(self, receipt):
        with self.connect() as db:
            db.execute("DELETE FROM reply_claims WHERE receipt=? AND state IN ('sending','uncertain')", (receipt,))
            db.execute("DELETE FROM reply_meter_claims WHERE reply_receipt=?", (receipt,))

    def finish(self, receipt):
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO delivered VALUES (?,unixepoch())", (receipt,))
            db.execute("""INSERT OR IGNORE INTO delivered SELECT meter_receipt, unixepoch()
                FROM reply_meter_claims WHERE reply_receipt=?""", (receipt,))
            db.execute("DELETE FROM reply_meter_claims WHERE reply_receipt=?", (receipt,))
            self._clear_tickets(db, receipt)
            db.execute("DELETE FROM reply_claims WHERE receipt=?", (receipt,))
            self._prune_finished(db)

    @staticmethod
    def _has_delivery(db, receipt):
        return db.execute("SELECT 1 FROM delivered WHERE receipt=?", (receipt,)).fetchone() is not None

    @staticmethod
    def _claim_state(db, receipt):
        row = db.execute("SELECT state FROM reply_claims WHERE receipt=?", (receipt,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _clear_tickets(db, receipt):
        db.execute("DELETE FROM replies WHERE id IN (SELECT ticket FROM reply_receipts WHERE receipt=?)", (receipt,))
        db.execute("DELETE FROM reply_receipts WHERE receipt=?", (receipt,))

    @staticmethod
    def _prune_finished(db):
        db.execute("DELETE FROM delivered WHERE finished < unixepoch()-86400")
        db.execute("""DELETE FROM reply_meter_claims WHERE reply_receipt IN (
            SELECT receipt FROM reply_claims WHERE state='inline' AND created < unixepoch()-86400)""")
        db.execute("DELETE FROM reply_claims WHERE state='inline' AND created < unixepoch()-86400")

    def pending(self):
        if not self.path.exists():
            return []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for (receipt,) in db.execute("SELECT receipt FROM reply_claims WHERE state='sending'").fetchall():
                db.execute("UPDATE reply_claims SET state='uncertain', feedback=? WHERE receipt=?",
                           (reply_feedback_id(), receipt))
            candidates = db.execute("""SELECT id, CAST(scope AS BLOB), CAST(address AS BLOB),
                CAST(bot AS BLOB), CAST(sender AS BLOB), CAST(result AS BLOB) FROM replies
                WHERE id NOT IN (SELECT id FROM quarantined_replies)
                  AND id NOT IN (SELECT ticket FROM reply_receipts JOIN reply_claims USING (receipt))
                ORDER BY id""").fetchall()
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
                    db.execute("DELETE FROM reply_receipts WHERE ticket=?", (ticket,))
                    db.execute("DELETE FROM reply_read_leases WHERE ticket=?", (ticket,))
                    continue
                pending.append((ticket, *row))
                seen.add(key)
            return pending
