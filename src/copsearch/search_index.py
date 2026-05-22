"""SQLite FTS5 full-text index over Copilot session conversations.

Storage layout
--------------
A single SQLite database at ``~/.copsearch/index.db`` with two tables:

``messages`` (FTS5 virtual table)
    One row per indexable chunk (see :mod:`copsearch.indexer`). Columns:
    ``session_id``, ``kind``, ``content``. Tokenizer is ``porter unicode61``
    so "fork" matches "forking" / "forked".

``session_index_meta``
    One row per indexed session, tracking the ``events.jsonl`` mtime used
    when it was indexed. The session is fresh iff its row's
    ``events_mtime`` ``>=`` the current source mtime — same invalidation
    strategy used by :mod:`copsearch.cache`.

Search
------
:meth:`SearchIndex.search` returns session ids in BM25-relevance order.
Per-message BM25 scores (SQLite's ``bm25()`` returns negative numbers; more
negative = more relevant) are summed per session and sorted ascending.

Query construction is forgiving: each whitespace token is sanitised to
``[a-z0-9_]``, very short tokens are kept literally, longer tokens get a
``*`` suffix so search-as-you-type matches partial words.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from copsearch.cache import get as get_normalized
from copsearch.indexer import iter_messages
from copsearch.session import Session

DEFAULT_INDEX_PATH: Path = Path.home() / ".copsearch" / "index.db"

# Tokens shorter than this are kept literal (no `*` suffix); FTS5 dislikes
# very short prefix terms.
_PREFIX_MIN_LEN = 2
# Strip anything outside this alphabet from query tokens before they hit FTS5.
_TOKEN_SANITISE_RE = re.compile(r"[^a-z0-9_]+")


@dataclass
class IndexStats:
    db_path: Path
    sessions: int
    messages: int
    db_bytes: int
    stale_sessions: int  # in the supplied session list but mtime > indexed_at


class SearchIndex:
    """Thin wrapper around a SQLite FTS5 database.

    Instances are cheap. The connection is created lazily and held for the
    instance's lifetime. All public methods take an internal lock so the
    background indexer thread and the foreground TUI search can share the
    same instance safely.
    """

    SCHEMA_VERSION = 1

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_INDEX_PATH
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    # ── Connection / schema ──────────────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        # Take the lock around the full check-and-create so two threads
        # racing on the first call can't both build a connection and leak
        # one. After bootstrap this becomes a cheap uncontended acquire.
        with self._lock:
            if self._conn is not None:
                return self._conn
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.db_path,
                check_same_thread=False,  # background indexer + foreground search
                isolation_level=None,  # explicit transactions only
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._bootstrap(conn)
            self._conn = conn
            return conn

    def _bootstrap(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS messages USING fts5(
                session_id UNINDEXED,
                kind       UNINDEXED,
                content,
                tokenize='porter unicode61'
            );

            CREATE TABLE IF NOT EXISTS session_index_meta (
                session_id   TEXT PRIMARY KEY,
                events_mtime REAL NOT NULL,
                indexed_at   REAL NOT NULL,
                msg_count    INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS schema_meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        cur = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        )
        row = cur.fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (str(self.SCHEMA_VERSION),),
            )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @contextmanager
    def _txn(self):
        conn = self._connect()
        with self._lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    # ── Freshness ────────────────────────────────────────────────────────

    @staticmethod
    def _events_mtime(session: Session) -> float:
        events_path = session.session_dir / "events.jsonl"
        try:
            return events_path.stat().st_mtime
        except OSError:
            return 0.0

    def needs_reindex(self, session: Session) -> bool:
        """True if the session is missing from the index or its events.jsonl
        has been written since the last index pass."""
        conn = self._connect()
        with self._lock:
            cur = conn.execute(
                "SELECT events_mtime FROM session_index_meta WHERE session_id=?",
                (session.id,),
            )
            row = cur.fetchone()
        if row is None:
            return True
        return self._events_mtime(session) > row[0]

    # ── Indexing ─────────────────────────────────────────────────────────

    def upsert_session(self, session: Session) -> int:
        """Re-index a single session. Returns the number of rows written.

        Always a full replace within one transaction: delete the old rows
        for this session id, insert the new ones, update the meta row.
        Cheap enough at our scale and avoids partial-update corner cases.
        """
        mtime = self._events_mtime(session)
        normalized = get_normalized(session)
        rows = list(iter_messages(normalized))

        with self._txn() as conn:
            conn.execute(
                "DELETE FROM messages WHERE session_id=?", (session.id,)
            )
            conn.executemany(
                "INSERT INTO messages(session_id, kind, content) VALUES (?,?,?)",
                ((session.id, m.kind, m.content) for m in rows),
            )
            conn.execute(
                """
                INSERT INTO session_index_meta(session_id, events_mtime,
                                               indexed_at, msg_count)
                VALUES (?,?,?,?)
                ON CONFLICT(session_id) DO UPDATE SET
                    events_mtime=excluded.events_mtime,
                    indexed_at=excluded.indexed_at,
                    msg_count=excluded.msg_count
                """,
                (session.id, mtime, time.time(), len(rows)),
            )
        return len(rows)

    def remove_session(self, session_id: str) -> None:
        with self._txn() as conn:
            conn.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
            conn.execute(
                "DELETE FROM session_index_meta WHERE session_id=?", (session_id,)
            )

    def gc(self, keep_ids: Iterable[str]) -> int:
        """Drop rows for any indexed session whose id is not in ``keep_ids``."""
        keep = set(keep_ids)
        conn = self._connect()
        with self._lock:
            cur = conn.execute("SELECT session_id FROM session_index_meta")
            indexed = {r[0] for r in cur.fetchall()}
        orphans = indexed - keep
        for sid in orphans:
            self.remove_session(sid)
        return len(orphans)

    def rebuild(self, sessions: Iterable[Session]) -> int:
        """Nuke the index and reindex every session. Returns rows written."""
        conn = self._connect()
        with self._lock:
            conn.execute("DELETE FROM messages")
            conn.execute("DELETE FROM session_index_meta")
        total = 0
        for s in sessions:
            total += self.upsert_session(s)
        return total

    # ── Search ───────────────────────────────────────────────────────────

    @staticmethod
    def build_match_expr(query: str) -> str:
        """Convert free-form user input into an FTS5 MATCH expression.

        Implicit AND across tokens. Tokens ≥ :data:`_PREFIX_MIN_LEN` chars
        get a ``*`` suffix so search-as-you-type matches partial words.
        Empty / pure-punctuation queries return ``""`` — caller must check
        and skip the MATCH path.
        """
        tokens: list[str] = []
        for raw in query.lower().split():
            cleaned = _TOKEN_SANITISE_RE.sub("", raw)
            if not cleaned:
                continue
            if len(cleaned) >= _PREFIX_MIN_LEN:
                tokens.append(f"{cleaned}*")
            else:
                tokens.append(cleaned)
        return " ".join(tokens)

    def search(self, query: str, limit: int = 500) -> list[str]:
        """Return session ids matching ``query`` in BM25-relevance order.

        Empty result for an empty / unparseable query. Per-message BM25 scores
        are summed per session; lower (more negative) is more relevant.
        """
        expr = self.build_match_expr(query)
        if not expr:
            return []
        conn = self._connect()
        with self._lock:
            try:
                # FTS5's auto ``rank`` column is the per-row BM25 score.
                # ``bm25(messages)`` is only legal as a bare expression, not
                # inside an aggregate — so we sum ``rank`` instead.
                cur = conn.execute(
                    """
                    SELECT session_id, SUM(rank) AS score
                    FROM messages
                    WHERE messages MATCH ?
                    GROUP BY session_id
                    ORDER BY score ASC
                    LIMIT ?
                    """,
                    (expr, limit),
                )
                return [row[0] for row in cur.fetchall()]
            except sqlite3.OperationalError:
                # Malformed MATCH expression — treat as no results rather
                # than crashing the TUI.
                return []

    # ── Stats ────────────────────────────────────────────────────────────

    def stats(self, sessions: list[Session] | None = None) -> IndexStats:
        conn = self._connect()
        with self._lock:
            sess_cnt = conn.execute(
                "SELECT COUNT(*) FROM session_index_meta"
            ).fetchone()[0]
            msg_cnt = conn.execute(
                "SELECT COALESCE(SUM(msg_count),0) FROM session_index_meta"
            ).fetchone()[0]
        try:
            db_bytes = self.db_path.stat().st_size
        except OSError:
            db_bytes = 0
        stale = 0
        if sessions is not None:
            stale = sum(1 for s in sessions if self.needs_reindex(s))
        return IndexStats(
            db_path=self.db_path,
            sessions=sess_cnt,
            messages=msg_cnt,
            db_bytes=db_bytes,
            stale_sessions=stale,
        )


# ── Public helpers ───────────────────────────────────────────────────────────


def refresh_index(
    sessions: list[Session],
    index: SearchIndex,
    *,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> int:
    """Bring ``index`` up to date with the supplied session list.

    Indexes any stale/missing sessions, garbage-collects rows for sessions no
    longer present, and returns the count of sessions successfully (re)indexed
    — sessions that fail with OSError/sqlite3.Error are skipped and not
    counted. ``progress_cb(done, total, session_id)`` fires after each
    successful upsert and may raise to abort.
    """
    stale = [s for s in sessions if index.needs_reindex(s)]
    total = len(stale)
    succeeded = 0
    for i, s in enumerate(stale, 1):
        try:
            index.upsert_session(s)
        except (OSError, sqlite3.Error):
            # Skip — one bad session must not kill the whole refresh.
            continue
        succeeded += 1
        if progress_cb is not None:
            try:
                progress_cb(i, total, s.id)
            except Exception:
                return succeeded
    index.gc(s.id for s in sessions)
    return succeeded


def start_background_refresh(
    sessions: list[Session],
    index: SearchIndex,
    *,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> threading.Thread:
    """Spawn a daemon thread that runs :func:`refresh_index`. Returns it so
    callers can ``join()`` if they ever want to (the TUI doesn't)."""

    def _run() -> None:
        try:
            refresh_index(sessions, index, progress_cb=progress_cb)
        except Exception:
            # Never let an indexer crash kill the main app.
            pass

    t = threading.Thread(
        target=_run, name="copsearch-indexer", daemon=True
    )
    t.start()
    return t


__all__ = [
    "DEFAULT_INDEX_PATH",
    "IndexStats",
    "SearchIndex",
    "refresh_index",
    "start_background_refresh",
]
