"""Durable state of the review channel.

- deliveries: GitLab retries until it gets a 2xx, so one delivery can arrive
  twice; a second review would publish every comment twice.
- runs: per-MR run log behind the hourly limit, the last line of defence
  against a reply loop burning the model quota.
- drafts: proposed actions waiting for approval in Telegram. Each draft of an
  MR gets the next version, and ``replaced`` marks a draft that overwrote one
  the human may still have been reading.
- telegram offset: so a restart does not replay old approvals.
- reviews: the archive. One row per review run with its Claude session, the
  task keys it concerns, and a log of everything said about it, so a later
  question can be answered from it. Each review is also exported as a Markdown
  file the agent can search, in a folder per project.

MR numbers repeat between projects, so everything about an MR is keyed by the
project's short name and the number (:class:`MrRef`). Telegram numbers messages
per chat, so a message is keyed by its chat and id.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import threading
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from nanobot.channels.gitlab_review.proposals import ProposedAction
from nanobot.channels.gitlab_review.refs import MrRef

DELIVERY_RETENTION = timedelta(days=14)
DRAFT_MESSAGE_RETENTION = timedelta(days=30)
MAX_EVENT_CHARS = 20000
CHECK_HISTORY = 20


class StoredDraft(NamedTuple):
    head_sha: str
    actions: tuple[ProposedAction, ...]
    version: int
    replaced: bool


class ReviewRecord(NamedTuple):
    id: int
    project: str
    iid: int | None
    title: str
    web_url: str
    task_keys: tuple[str, ...]
    kind: str
    session_id: str
    head_sha: str
    started_at: str
    status: str
    author: str = ""

    @property
    def ref(self) -> MrRef | None:
        return MrRef(self.project, self.iid) if self.iid is not None else None


class ReviewEvent(NamedTuple):
    at: str
    who: str
    text: str


_REVIEW_COLUMNS = (
    "id, project, mr_iid, title, web_url, task_keys, kind, session_id, head_sha, started_at, status, author"
)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_key TEXT PRIMARY KEY,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_runs (
    project TEXT NOT NULL,
    mr_iid INTEGER NOT NULL,
    started_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_drafts (
    project TEXT NOT NULL,
    mr_iid INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    actions TEXT NOT NULL,
    created_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    replaced INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project, mr_iid)
);
CREATE TABLE IF NOT EXISTS draft_messages (
    chat_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    project TEXT NOT NULL,
    mr_iid INTEGER NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS draft_versions (
    project TEXT NOT NULL,
    mr_iid INTEGER NOT NULL,
    last_version INTEGER NOT NULL,
    PRIMARY KEY (project, mr_iid)
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    mr_iid INTEGER,
    title TEXT NOT NULL,
    web_url TEXT NOT NULL,
    task_keys TEXT NOT NULL,
    kind TEXT NOT NULL,
    session_id TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    started_at TEXT NOT NULL,
    status TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    published INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS review_events (
    review_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    who TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_messages (
    chat_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    review_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS check_verdicts (
    project TEXT NOT NULL,
    mr_iid INTEGER NOT NULL,
    at TEXT NOT NULL,
    check_name TEXT NOT NULL,
    place TEXT NOT NULL,
    confidence REAL NOT NULL,
    confirmed INTEGER NOT NULL,
    why TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS person_evidence (
    username TEXT NOT NULL,
    at TEXT NOT NULL,
    project TEXT NOT NULL,
    mr_iid INTEGER,
    text TEXT NOT NULL
);
"""


class GitLabReviewStateStore:
    def __init__(self, db_path: Path, archive_dir: Path | None = None) -> None:
        self._path = db_path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self.archive_dir = archive_dir or db_path.parent / "archive"
        self._lock = threading.Lock()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def import_single_project(self, source: Path, project: str, chat_id: str) -> None:
        """Copy the records of a single-project database, filing them under *project* and *chat_id*.

        Runs in one transaction and leaves the source database and its archive as they are.
        """
        added = {"project": project, "chat_id": chat_id}
        with self._lock, closing(sqlite3.connect(source, timeout=10.0)) as old, self._connect() as conn:
            tables = [row[0] for row in old.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            for table in tables:
                wanted = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
                present = {row[1] for row in old.execute(f"PRAGMA table_info({table})")}
                filled = [name for name in wanted if name in added]
                kept = [name for name in wanted if name in present]
                if table.startswith("sqlite_") or not kept:
                    continue
                values = [added[name] for name in filled]
                conn.executemany(
                    f"INSERT INTO {table} ({', '.join([*filled, *kept])}) VALUES ({_marks([*filled, *kept])})",
                    ((*values, *row) for row in old.execute(f"SELECT {', '.join(kept)} FROM {table} ORDER BY rowid")),
                )
            conn.execute(
                "UPDATE kv SET key = 'recheck:' || ? || '!' || substr(key, 9) WHERE key LIKE 'recheck:%'",
                (project,),
            )
        folder = self.archive_of(project)
        folder.mkdir(parents=True, exist_ok=True)
        for path in (source.parent / "archive").glob("*.md"):
            shutil.copy2(path, folder / path.name)

    def is_empty(self) -> bool:
        """Whether nothing was ever recorded here."""
        with self._lock, self._connect() as conn:
            return conn.execute("SELECT 1 FROM reviews UNION ALL SELECT 1 FROM kv LIMIT 1").fetchone() is None

    def archive_of(self, project: str) -> Path:
        return self.archive_dir / project

    def claim(self, delivery_key: str) -> bool:
        """Record a delivery; return ``False`` when it was already claimed."""
        moment = datetime.now()
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM webhook_deliveries WHERE received_at < ?",
                ((moment - DELIVERY_RETENTION).isoformat(),),
            )
            cursor = conn.execute(
                "INSERT OR IGNORE INTO webhook_deliveries "
                "(delivery_key, received_at) VALUES (?, ?)",
                (delivery_key, moment.isoformat()),
            )
            return cursor.rowcount > 0

    def release(self, delivery_key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM webhook_deliveries WHERE delivery_key = ?", (delivery_key,))

    def try_start_run(self, ref: MrRef, limit_per_hour: int, now: datetime | None = None) -> bool:
        """Count a run unless the MR already used its hourly budget."""
        moment = now or datetime.now()
        since = (moment - timedelta(hours=1)).isoformat()
        with self._lock, self._connect() as conn:
            (count,) = conn.execute(
                "SELECT COUNT(*) FROM review_runs WHERE project = ? AND mr_iid = ? AND started_at > ?",
                (*ref, since),
            ).fetchone()
            if count >= limit_per_hour:
                return False
            conn.execute(
                "INSERT INTO review_runs (project, mr_iid, started_at) VALUES (?, ?, ?)",
                (*ref, moment.isoformat()),
            )
            return True

    def run_slot_frees_at(self, ref: MrRef, limit_per_hour: int, now: datetime | None = None) -> datetime:
        """When the MR may start a run again under its hourly budget."""
        moment = now or datetime.now()
        since = (moment - timedelta(hours=1)).isoformat()
        with self._lock, self._connect() as conn:
            started = [
                row[0] for row in conn.execute(
                    "SELECT started_at FROM review_runs WHERE project = ? AND mr_iid = ? AND started_at > ? "
                    "ORDER BY started_at",
                    (*ref, since),
                )
            ]
        if len(started) < limit_per_hour:
            return moment
        return datetime.fromisoformat(started[len(started) - limit_per_hour]) + timedelta(hours=1)

    def record_draft_messages(self, ref: MrRef, version: int, chat_id: str, message_ids: list[int]) -> None:
        """Remember which Telegram messages show this draft, so a reply can name it."""
        moment = datetime.now()
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM draft_messages WHERE created_at < ?",
                ((moment - DRAFT_MESSAGE_RETENTION).isoformat(),),
            )
            conn.executemany(
                "INSERT OR REPLACE INTO draft_messages (chat_id, message_id, project, mr_iid, version, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(chat_id, mid, *ref, version, moment.isoformat()) for mid in message_ids],
            )

    def draft_for_message(self, chat_id: str, message_id: int) -> tuple[MrRef, int] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT project, mr_iid, version FROM draft_messages WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
        return (MrRef(str(row[0]), int(row[1])), int(row[2])) if row else None

    def next_draft_version(self, ref: MrRef) -> int:
        """Reserve the version number of the next draft of this MR."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT last_version FROM draft_versions WHERE project = ? AND mr_iid = ?", ref
            ).fetchone()
            version = (int(row[0]) if row else 0) + 1
            conn.execute(
                "INSERT OR REPLACE INTO draft_versions (project, mr_iid, last_version) VALUES (?, ?, ?)",
                (*ref, version),
            )
        return version

    def save_draft(
        self, ref: MrRef, head_sha: str, actions: tuple[ProposedAction, ...], version: int
    ) -> None:
        payload = json.dumps([asdict(action) for action in actions], ensure_ascii=False)
        with self._lock, self._connect() as conn:
            replaced = conn.execute(
                "SELECT 1 FROM review_drafts WHERE project = ? AND mr_iid = ?", ref
            ).fetchone() is not None
            conn.execute(
                "INSERT OR REPLACE INTO review_drafts "
                "(project, mr_iid, head_sha, actions, created_at, version, replaced) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (*ref, head_sha, payload, datetime.now().isoformat(), version, int(replaced)),
            )

    def load_draft(self, ref: MrRef) -> StoredDraft | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT head_sha, actions, version, replaced FROM review_drafts WHERE project = ? AND mr_iid = ?",
                ref,
            ).fetchone()
        if row is None:
            return None
        head_sha, raw, version, replaced = row
        actions = tuple(ProposedAction(**item) for item in json.loads(raw))
        return StoredDraft(str(head_sha), actions, int(version), bool(replaced))

    def delete_draft(self, ref: MrRef) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM review_drafts WHERE project = ? AND mr_iid = ?", ref)

    def pending_drafts(self, projects: list[str]) -> list[tuple[MrRef, int]]:
        """``(ref, version)`` of every draft of *projects* waiting for a decision, oldest first."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT project, mr_iid, version FROM review_drafts WHERE project IN ({_marks(projects)}) "
                "ORDER BY created_at",
                projects,
            ).fetchall()
        return [(MrRef(str(project), int(iid)), int(version)) for project, iid, version in rows]

    def start_review(
        self,
        *,
        project: str,
        iid: int | None,
        title: str,
        web_url: str,
        task_keys: list[str],
        kind: str,
        session_id: str,
        head_sha: str,
        author: str = "",
    ) -> ReviewRecord:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO reviews (project, mr_iid, title, web_url, task_keys, kind, session_id, "
                "head_sha, started_at, status, author) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    project, iid, title, web_url, " ".join(task_keys), kind, session_id, head_sha,
                    datetime.now().isoformat(timespec="seconds"), "in progress", author,
                ),
            )
            review_id = int(cursor.lastrowid or 0)
        record = self.get_review(review_id)
        assert record is not None
        self._export(record)
        return record

    def get_review(self, review_id: int) -> ReviewRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT {_REVIEW_COLUMNS} FROM reviews WHERE id = ?", (review_id,)
            ).fetchone()
        return _record(row) if row else None

    def latest_review(self, ref: MrRef) -> ReviewRecord | None:
        """The newest review of this MR (a reply in its thread counts too)."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT {_REVIEW_COLUMNS} FROM reviews WHERE project = ? AND mr_iid = ? "
                "AND kind != 'chat' ORDER BY id DESC LIMIT 1",
                ref,
            ).fetchone()
        return _record(row) if row else None

    def find_reviews(self, project: str, iids: list[int], keys: list[str], limit: int) -> list[ReviewRecord]:
        """Reviews of the project's given MRs or naming the given task keys, newest first."""
        if not iids and not keys:
            return []
        clauses: list[str] = []
        params: list[object] = [project]
        if iids:
            clauses.append(f"mr_iid IN ({_marks(iids)})")
            params.extend(iids)
        for key in keys:
            clauses.append("(' ' || task_keys || ' ') LIKE ?")
            params.append(f"% {key} %")
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_REVIEW_COLUMNS} FROM reviews WHERE project = ? AND kind != 'chat' AND "
                f"({' OR '.join(clauses)}) ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [_record(row) for row in rows]

    def add_evidence(self, username: str, project: str, iid: int | None, text: str) -> None:
        """Keep one observation about a developer until the daily consolidation weighs it."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO person_evidence (username, at, project, mr_iid, text) VALUES (?, ?, ?, ?, ?)",
                (username, datetime.now().isoformat(timespec="seconds"), project, iid, text),
            )

    def add_check_verdict(
        self, ref: MrRef, check: str, place: str, confidence: float, *, confirmed: bool, why: str
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO check_verdicts (project, mr_iid, at, check_name, place, confidence, confirmed, why) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    *ref, datetime.now().isoformat(timespec="seconds"), check, place, confidence,
                    int(confirmed), why,
                ),
            )

    def check_record(self, project: str, check: str) -> tuple[int, int]:
        """``(confirmed, judged)`` over the latest signals of this check in the project."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT confirmed FROM check_verdicts WHERE project = ? AND check_name = ? "
                "ORDER BY rowid DESC LIMIT ?",
                (project, check, CHECK_HISTORY),
            ).fetchall()
        return sum(int(row[0]) for row in rows), len(rows)

    def reviewed_head(self, ref: MrRef, head_sha: str) -> bool:
        """Whether the reviewer finished looking at this MR at this commit.

        A full review counts, and so does a check of a reply in one of its
        threads: both end with the MR judged at that commit. An interrupted run
        does not.
        """
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM reviews WHERE project = ? AND mr_iid = ? AND head_sha = ? "
                "AND kind IN ('review', 'thread') AND status != 'in progress' LIMIT 1",
                (*ref, head_sha),
            ).fetchone()
        return row is not None

    def evidence_users(self, since: datetime) -> list[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT username FROM person_evidence WHERE at >= ?",
                (since.isoformat(timespec="seconds"),),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def evidence_for(self, username: str, since: datetime) -> list[tuple[str, MrRef | None, str]]:
        """``(date, ref, text)`` of the observations about *username* since *since*, oldest first."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT at, project, mr_iid, text FROM person_evidence WHERE username = ? COLLATE NOCASE "
                "AND at >= ? ORDER BY rowid",
                (username, since.isoformat(timespec="seconds")),
            ).fetchall()
        return [
            (str(at)[:10], MrRef(str(project), int(iid)) if iid is not None else None, str(text))
            for at, project, iid, text in rows
        ]

    def reviewed_since(self, since: datetime, limit: int) -> list[MrRef]:
        """MRs reviewed or discussed since *since*, newest first."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT project, mr_iid, MAX(started_at) AS last FROM reviews WHERE mr_iid IS NOT NULL "
                "AND started_at >= ? GROUP BY project, mr_iid ORDER BY last DESC LIMIT ?",
                (since.isoformat(timespec="seconds"), limit),
            ).fetchall()
        return [MrRef(str(row[0]), int(row[1])) for row in rows]

    def add_published(self, review_id: int, count: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE reviews SET published = published + ? WHERE id = ?", (count, review_id)
            )

    def author_stats(self, username: str) -> str:
        """How often this developer's MRs were reviewed and commented on, counted in code."""
        with self._lock, self._connect() as conn:
            reviewed, published = conn.execute(
                "SELECT COUNT(DISTINCT project || '!' || mr_iid), COALESCE(SUM(published), 0) FROM reviews "
                "WHERE kind != 'chat' AND author = ? COLLATE NOCASE",
                (username,),
            ).fetchone()
        if not reviewed:
            return ""
        return f"MRs of theirs reviewed: {reviewed}, comments published: {published}."

    def latest_active_review(self, since: datetime, projects: list[str]) -> ReviewRecord | None:
        """The review or conversation of *projects* with the most recent message after *since*."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT review_id FROM review_events JOIN reviews ON reviews.id = review_id "
                f"WHERE at >= ? AND project IN ({_marks(projects)}) ORDER BY review_events.rowid DESC LIMIT 1",
                (since.isoformat(timespec="seconds"), *projects),
            ).fetchone()
        return self.get_review(int(row[0])) if row else None

    def bind_review(
        self, review_id: int, *, iid: int, title: str, web_url: str, head_sha: str, author: str
    ) -> ReviewRecord | None:
        """Tie a conversation that started without an MR to the MR it turned out to be about."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE reviews SET mr_iid = ?, title = ?, web_url = ?, head_sha = ?, author = ?, "
                "kind = 'conversation' WHERE id = ? AND mr_iid IS NULL",
                (iid, title, web_url, head_sha, author, review_id),
            )
        self._export_id(review_id)
        return self.get_review(review_id)

    def set_review_status(self, review_id: int, status: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE reviews SET status = ? WHERE id = ?", (status, review_id))
        self._export_id(review_id)

    def add_event(self, review_id: int, who: str, text: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO review_events (review_id, at, who, text) VALUES (?, ?, ?, ?)",
                (
                    review_id, datetime.now().isoformat(timespec="seconds"), who,
                    text[:MAX_EVENT_CHARS],
                ),
            )
        self._export_id(review_id)

    def events(self, review_id: int) -> list[ReviewEvent]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT at, who, text FROM review_events WHERE review_id = ? ORDER BY rowid",
                (review_id,),
            ).fetchall()
        return [ReviewEvent(str(at), str(who), str(text)) for at, who, text in rows]

    def record_review_messages(self, review_id: int, chat_id: str, message_ids: list[int]) -> None:
        """Remember which Telegram messages belong to this review's conversation."""
        with self._lock, self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO review_messages (chat_id, message_id, review_id) VALUES (?, ?, ?)",
                [(chat_id, mid, review_id) for mid in message_ids],
            )

    def review_for_message(self, chat_id: str, message_id: int) -> ReviewRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT review_id FROM review_messages WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
        return self.get_review(int(row[0])) if row else None

    def render_review(self, record: ReviewRecord) -> str:
        """The archive entry of one review as Markdown."""
        mr = f"MR {record.ref}" if record.ref is not None else f"Conversation about {record.project} without an MR"
        lines = [f"# {mr} {record.title}".rstrip()]
        if record.web_url:
            lines.append(record.web_url)
        lines.append("")
        if record.task_keys:
            lines.append(f"- Tasks: {', '.join(record.task_keys)}")
        if record.author:
            lines.append(f"- MR author: {record.author}")
        lines += [
            f"- Kind: {record.kind}",
            f"- Started: {record.started_at}",
            f"- Status: {record.status}",
            f"- Commit: {record.head_sha or '—'}",
            f"- Claude session: {record.session_id}",
        ]
        for event in self.events(record.id):
            lines += ["", f"## {event.at} — {event.who}", "", event.text]
        return "\n".join(lines) + "\n"

    def _export_id(self, review_id: int) -> None:
        record = self.get_review(review_id)
        if record is not None:
            self._export(record)

    def _export(self, record: ReviewRecord) -> None:
        suffix = f"mr{record.iid}" if record.iid is not None else "chat"
        folder = self.archive_of(record.project)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{record.id:05d}-{suffix}.md"
        path.write_text(self.render_review(record), encoding="utf-8")

    def get_value(self, key: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else None

    def set_value(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, value))


def _marks(values: Sequence[object]) -> str:
    return ", ".join("?" * len(values))


def _record(row: tuple[object, ...]) -> ReviewRecord:
    review_id, project, iid, title, web_url, keys, kind, session_id, head_sha, started_at, status, author = row
    return ReviewRecord(
        id=int(str(review_id)),
        project=str(project),
        iid=int(str(iid)) if iid is not None else None,
        title=str(title),
        web_url=str(web_url),
        task_keys=tuple(str(keys).split()),
        kind=str(kind),
        session_id=str(session_id),
        head_sha=str(head_sha),
        started_at=str(started_at),
        status=str(status),
        author=str(author or ""),
    )
