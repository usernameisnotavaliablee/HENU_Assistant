"""Private journal of QQ replies promised after the model's turn ends."""
from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import sqlite3
import stat

from campus_core.electricity_meter import MeterAddress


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

    def remove(self, ticket):
        with self.connect() as db:
            db.execute("DELETE FROM replies WHERE id=?", (ticket,))

    def pending(self):
        if not self.path.exists():
            return []
        with self.connect() as db:
            return [(ticket, scope, MeterAddress(**json.loads(address)), (bot, sender),
                     json.loads(result) if result is not None else None)
                    for ticket, scope, address, bot, sender, result in
                    db.execute("SELECT id,scope,address,bot,sender,result FROM replies ORDER BY id")]
