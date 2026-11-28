import hashlib
import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path


class Conflict(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def uid():
    return uuid.uuid4().hex


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class Store:
    def __init__(self, root: Path):
        self.db = root / "state.sqlite3"
        with self.connection() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS characters (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL,
                remote_id TEXT, input_path TEXT, rig_path TEXT, blend_path TEXT, settings TEXT NOT NULL,
                created_at TEXT NOT NULL, template_version TEXT
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, character_id TEXT NOT NULL REFERENCES characters(id),
                payload TEXT NOT NULL, status TEXT NOT NULL, stage TEXT NOT NULL, checkpoint TEXT NOT NULL,
                code TEXT, message TEXT, retryable INTEGER NOT NULL DEFAULT 0, artifact TEXT,
                idem TEXT UNIQUE, fingerprint TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(characters)")}
            if "template_version" not in columns:
                db.execute("ALTER TABLE characters ADD COLUMN template_version TEXT")
                db.execute("UPDATE characters SET template_version='1.0' WHERE source='template'")

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.db, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def character(self, cid):
        with self.connection() as db:
            row = db.execute("SELECT * FROM characters WHERE id=?", (cid,)).fetchone()
            return dict(row) if row else None

    def characters(self):
        with self.connection() as db:
            return [dict(r) for r in db.execute("SELECT * FROM characters ORDER BY created_at,id")]

    def job(self, jid):
        with self.connection() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            return dict(row) if row else None

    def replay(self, key, fingerprint):
        if not key:
            return None
        with self.connection() as db:
            row = db.execute("SELECT * FROM jobs WHERE idem=?", (key,)).fetchone()
            if row and row["fingerprint"] != fingerprint:
                raise Conflict("This Idempotency-Key was used with different input.")
            return dict(row) if row else None

    def enqueue(self, kind, payload, character_id, new_character, idem, fingerprint):
        jid = uid()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if idem:
                row = db.execute("SELECT * FROM jobs WHERE idem=?", (idem,)).fetchone()
                if row:
                    if row["fingerprint"] != fingerprint:
                        raise Conflict("This Idempotency-Key was used with different input.")
                    return dict(row)
            if new_character:
                db.execute("""INSERT INTO characters(id,name,source,status,remote_id,input_path,settings,created_at,template_version)
                            VALUES(?,?,?,?,?,?,?,?,?)""",
                           (character_id, new_character["name"], kind, "preparing", new_character.get("remote_id"),
                            new_character.get("input_path"), json.dumps(new_character.get("settings", {})), now(),
                            new_character.get("template_version")))
            db.execute("""INSERT INTO jobs(id,kind,character_id,payload,status,stage,checkpoint,idem,fingerprint,created_at,updated_at)
                          VALUES(?,?,?,?,'queued','start','{}',?,?,?,?)""",
                       (jid, kind, character_id, json.dumps(payload), idem, fingerprint, now(), now()))
            return dict(db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())

    def update_job(self, jid, **fields):
        if not fields.keys() <= {"status", "stage", "checkpoint", "code", "message", "retryable", "artifact"}:
            raise ValueError("Invalid job fields")
        fields["updated_at"] = now()
        with self.connection() as db:
            db.execute("UPDATE jobs SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE id=?", (*fields.values(), jid))
            if fields.get("status") == "failed":
                db.execute("UPDATE characters SET status='failed' WHERE id=(SELECT character_id FROM jobs WHERE id=? AND kind!='export')", (jid,))

    def update_character(self, cid, **fields):
        if not fields.keys() <= {"status", "rig_path", "blend_path", "remote_id", "name"}:
            raise ValueError("Invalid character fields")
        with self.connection() as db:
            db.execute("UPDATE characters SET " + ", ".join(f"{k}=?" for k in fields) + " WHERE id=?", (*fields.values(), cid))

    def recover(self):
        with self.connection() as db:
            db.execute("UPDATE jobs SET status='queued' WHERE status='running'")

    def claim(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # A paused browser or export monitor still owns the upstream account.
            # Local template construction and catalog registration can pass that queue.
            row = db.execute("""SELECT * FROM jobs AS j WHERE status='queued'
                 AND COALESCE(json_extract(checkpoint, '$.retry_at'),0) <= unixepoch('now') AND
                 (kind IN ('template','catalog') OR NOT EXISTS (
                    SELECT 1 FROM jobs AS p WHERE p.id != j.id AND
                    p.status IN ('queued','auth_required','needs_markers','browser_required','review_required') AND
                    p.stage IN ('browser','submitting','monitor','download')
                 )) ORDER BY CASE WHEN stage='start' THEN 1 ELSE 0 END, created_at,rowid LIMIT 1""").fetchone()
            if row:
                db.execute("UPDATE jobs SET status='running',updated_at=? WHERE id=?", (now(), row["id"]))
                return dict(row)

    def resume(self, jid):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if not row:
                return None
            if row["status"] in {"auth_required", "browser_required", "needs_markers", "review_required"} or (
                row["status"] == "failed" and row["retryable"]
            ):
                db.execute("UPDATE jobs SET status='queued',code=NULL,message=NULL,retryable=0,updated_at=? WHERE id=?", (now(), jid))
                if row["kind"] != "export":
                    db.execute("UPDATE characters SET status='preparing' WHERE id=?", (row["character_id"],))
            return dict(db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone())
