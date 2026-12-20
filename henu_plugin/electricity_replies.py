"""Private journal of QQ replies promised after the model's turn ends."""
import asyncio
from contextlib import closing, contextmanager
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


def answer_receipt(scope, target, address, result):
    answer = result.get("_answer_id")
    if answer:
        identity = (scope, target, "answer", answer)
    elif reads := result.get("_meter_reads"):
        # Legacy read IDs identify the physical reads. The ticket still says
        # which meters were requested, including a meter that failed to read.
        identity = (scope, target, address.meter or "both", sorted(reads))
    else:
        return None
    return hashlib.sha256(repr(identity).encode()).hexdigest()


def qq_rejection(exc):
    if isinstance(exc, (ConnectionRefusedError, httpx.ConnectError, httpx.ConnectTimeout)):
        return "temporary"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
    elif isinstance(exc, ActionCallError):
        # The QQ host adapter reports explicit HTTP rejections with this fixed
        # message. The SDK can wrap the exception type while relaying it.
        match = re.fullmatch(r"(?:ActionCallError: )*(?:ValueError: )?Failed to send private message: HTTP (\d{3})", str(exc))
        status = int(match[1]) if match else 0
    else:
        return None
    if status in {401, 429}:
        return "temporary"
    if status in {400, 403, 404, 405, 413, 415, 422}:
        return "permanent"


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
    answer = result.get("_answer_id", "legacy")
    if (not isinstance(message, str) or not message.strip()
            or not isinstance(answer, str) or not answer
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
        with closing(sqlite3.connect(self.path, timeout=0.1)) as db, db:
            if db.execute("PRAGMA user_version").fetchone() == (0,):
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS replies (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, address TEXT NOT NULL,
                        bot TEXT NOT NULL, sender TEXT NOT NULL, result TEXT);
                    CREATE TABLE IF NOT EXISTS delivered (
                        receipt TEXT PRIMARY KEY, finished INTEGER NOT NULL);
                    CREATE TABLE IF NOT EXISTS quarantined_replies (
                        id INTEGER PRIMARY KEY, feedback TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS reply_claims (
                        receipt TEXT PRIMARY KEY, state TEXT NOT NULL, feedback TEXT, created INTEGER NOT NULL);
                    CREATE TABLE IF NOT EXISTS reply_receipts (
                        ticket INTEGER PRIMARY KEY, receipt TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS reply_receipts_by_receipt ON reply_receipts(receipt);
                    CREATE TABLE IF NOT EXISTS reply_read_leases (
                        ticket INTEGER PRIMARY KEY, reader TEXT NOT NULL, expires INTEGER NOT NULL);
                    PRAGMA user_version = 1;
                    COMMIT;
                """)
            if not self._read_leases_have_reader(db):
                db.execute("BEGIN IMMEDIATE")
                if not self._read_leases_have_reader(db):
                    # Existing leases must keep their original expiry.
                    db.execute("ALTER TABLE reply_read_leases ADD COLUMN reader TEXT")
                db.commit()
            yield db

    def add(self, scope, address, target, reader=None, previous=None):
        with self.connect() as db:
            # 另一实例可能已经完成本机仍在排队的旧票。
            if previous is not None and db.execute(
                "SELECT 1 FROM replies WHERE id=? AND result IS NULL", (previous,)
            ).fetchone():
                return previous
            ticket = db.execute("INSERT INTO replies(scope,address,bot,sender) VALUES (?,?,?,?)",
                                (scope, json.dumps(asdict(address)), *target)).lastrowid
            if reader is not None:
                self._claim_read(db, ticket, reader, 60)
            return ticket

    def remember(self, ticket, result):
        with self.connect() as db:
            db.execute("UPDATE replies SET result=? WHERE id=?", (json.dumps(result, ensure_ascii=False), ticket))

    def claim_reads(self, tickets, reader, seconds=60):
        """True if leased, False if busy, None if the ticket has already been handled."""
        if not tickets:
            return {}
        try:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                return {ticket: self._claim_read(db, ticket, reader, seconds) for ticket in tickets}
        except sqlite3.OperationalError as exc:
            if not journal_busy(exc):
                raise
            return dict.fromkeys(tickets, False)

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

    def claim_reply(self, ticket, receipt, result, reader=None, feedback=None, inline=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT scope, bot, sender, address, link.receipt
                FROM replies
                LEFT JOIN reply_read_leases AS lease ON lease.ticket = replies.id
                LEFT JOIN reply_receipts AS link ON link.ticket = replies.id
                WHERE replies.id=? AND (lease.ticket IS NULL OR lease.reader IS ?)""", (ticket, reader)).fetchone()
            if row is None:
                return None
            scope, bot, sender, address, previous = row
            if previous:
                if reader is not None and previous != receipt:
                    return None
                receipt = previous
            elif reads := result.get("_meter_reads"):
                old_receipt = hashlib.sha256(repr((scope, (bot, sender), sorted(reads))).encode()).hexdigest()
                # Old per-meter hashes lack the question. Reuse an old claim
                # only when a linked ticket identifies the same request type.
                linked = db.execute("""SELECT 1 FROM reply_receipts JOIN replies ON replies.id=reply_receipts.ticket
                    WHERE receipt=? AND CASE WHEN json_valid(address)
                    THEN coalesce(json_extract(address, '$.meter'), 'both') END=?""",
                    (old_receipt, json.loads(address).get("meter") or "both")).fetchone()
                if linked:
                    receipt = old_receipt
            db.execute("INSERT OR IGNORE INTO reply_receipts VALUES (?,?)", (ticket, receipt))
            db.execute("UPDATE replies SET result=? WHERE id=?", (json.dumps(result, ensure_ascii=False), ticket))
            db.execute("DELETE FROM reply_read_leases WHERE ticket=?", (ticket,))
            state = db.execute("""SELECT 'delivered' FROM delivered WHERE receipt=?
                UNION ALL SELECT state FROM reply_claims WHERE receipt=?""", (receipt, receipt)).fetchone()
            if inline or state in (("delivered",), ("inline",)):
                self._clear_tickets(db, receipt)
                return None
            if state:
                return None
            # Persist uncertainty before entering the transport. A terminated
            # process may have handed the message to QQ without seeing its ACK.
            db.execute(
                "INSERT INTO reply_claims VALUES (?, 'uncertain', ?, unixepoch())",
                (receipt, feedback or reply_feedback_id()),
            )
            return receipt

    def release_unsent(self, receipt):
        with self.connect() as db:
            db.execute("DELETE FROM reply_claims WHERE receipt=? AND state IN ('sending','uncertain')", (receipt,))

    def finish(self, receipt):
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO delivered VALUES (?,unixepoch())", (receipt,))
            self._clear_tickets(db, receipt)
            db.execute("DELETE FROM reply_claims WHERE receipt=?", (receipt,))
            db.execute("DELETE FROM delivered WHERE finished < unixepoch()-86400")
            db.execute("DELETE FROM reply_claims WHERE state='inline' AND created < unixepoch()-86400")

    @staticmethod
    def _clear_tickets(db, receipt):
        db.execute("DELETE FROM replies WHERE id IN (SELECT ticket FROM reply_receipts WHERE receipt=?)", (receipt,))
        db.execute("DELETE FROM reply_receipts WHERE receipt=?", (receipt,))

    def pending(self):
        if not self.path.exists():
            return []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.create_function("new_feedback", 0, reply_feedback_id)
            db.execute("UPDATE reply_claims SET state='uncertain', feedback=new_feedback() WHERE state='sending'")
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
                saved = row[3]
                if saved and (saved.get("_answer_id") or saved.get("_meter_reads")):
                    pending.append((ticket, *row))
                    continue
                # Old tickets without read IDs stored the resolved room only
                # in successful reply text. Preserve their duplicate handling.
                completed = saved and saved.get("success") and saved.get("reply_text")
                question = (row[1].meter or "both") if completed else address
                key = (scope, bot, sender, result, question)
                if key in seen:
                    db.execute("DELETE FROM replies WHERE id=?", (ticket,))
                    db.execute("DELETE FROM reply_receipts WHERE ticket=?", (ticket,))
                    db.execute("DELETE FROM reply_read_leases WHERE ticket=?", (ticket,))
                    continue
                pending.append((ticket, *row))
                seen.add(key)
            return pending
