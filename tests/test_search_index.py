"""Tests for the SQLite FTS5 SearchIndex."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
import yaml

from copsearch.search_index import SearchIndex, refresh_index
from copsearch.session import load_sessions


def _make_session_with_events(
    tmp_path: Path,
    session_id: str,
    *,
    summary: str = "",
    user_messages: list[str] | None = None,
    cwd_name: str = "project",
) -> Path:
    """Create a minimal session dir that load_sessions + cache can normalize."""
    d = tmp_path / session_id
    d.mkdir()
    (d / "checkpoints").mkdir()
    (d / "files").mkdir()
    data = {
        "id": session_id,
        "cwd": str(tmp_path / cwd_name),
        "summary_count": 1 if summary else 0,
        "summary_v2": summary,
        "created_at": "2026-04-10T10:00:00Z",
        "updated_at": "2026-04-10T12:00:00Z",
    }
    (d / "workspace.yaml").write_text(yaml.dump(data))

    # Build a synthetic events.jsonl with one user turn per message.
    lines = []
    for i, msg in enumerate(user_messages or []):
        lines.append(
            '{"type":"user.message","data":{"content":'
            f'{_json_str(msg)}'
            ',"interactionId":"i' + str(i) + '"}}'
        )
    (d / "events.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""))
    return d


def _json_str(s: str) -> str:
    import json

    return json.dumps(s)


@pytest.fixture
def index(tmp_path: Path) -> SearchIndex:
    return SearchIndex(tmp_path / "index.db")


def test_schema_bootstraps(index: SearchIndex):
    # Stats on an empty index should not raise and should report zero.
    st = index.stats()
    assert st.sessions == 0
    assert st.messages == 0
    assert st.db_path.exists()


def test_upsert_and_search(tmp_path: Path, index: SearchIndex):
    _make_session_with_events(
        tmp_path,
        "11111111-1111-1111-1111-111111111111",
        user_messages=["debug the funeth driver crash on s21f2"],
    )
    _make_session_with_events(
        tmp_path,
        "22222222-2222-2222-2222-222222222222",
        user_messages=["update the readme for the build pipeline"],
    )
    sessions = load_sessions(tmp_path)
    for s in sessions:
        index.upsert_session(s)

    hits = index.search("funeth")
    assert hits == ["11111111-1111-1111-1111-111111111111"]

    hits = index.search("readme build")
    assert hits == ["22222222-2222-2222-2222-222222222222"]


def test_prefix_search_search_as_you_type(tmp_path: Path, index: SearchIndex):
    _make_session_with_events(
        tmp_path,
        "11111111-1111-1111-1111-111111111111",
        user_messages=["forking sessions in copsearch"],
    )
    sessions = load_sessions(tmp_path)
    for s in sessions:
        index.upsert_session(s)

    # Typing "fork" should match "forking" via the prefix wildcard.
    hits = index.search("fork")
    assert len(hits) == 1


def test_stemming_via_porter(tmp_path: Path, index: SearchIndex):
    _make_session_with_events(
        tmp_path,
        "11111111-1111-1111-1111-111111111111",
        user_messages=["the indexer indexes indexed indexing"],
    )
    sessions = load_sessions(tmp_path)
    for s in sessions:
        index.upsert_session(s)

    # Porter stemmer should fold the variants together.
    assert index.search("indexed")
    assert index.search("indexing")


def test_needs_reindex_mtime_invalidation(tmp_path: Path, index: SearchIndex):
    _make_session_with_events(
        tmp_path, "11111111-1111-1111-1111-111111111111",
        user_messages=["initial"],
    )
    sessions = load_sessions(tmp_path)
    s = sessions[0]
    assert index.needs_reindex(s) is True
    index.upsert_session(s)
    assert index.needs_reindex(s) is False

    # Bump the mtime by appending a new event.
    time.sleep(0.05)
    events = s.session_dir / "events.jsonl"
    events.write_text(events.read_text() + '{"type":"user.message","data":{"content":"more"}}\n')
    assert index.needs_reindex(s) is True


def test_gc_removes_orphans(tmp_path: Path, index: SearchIndex):
    _make_session_with_events(
        tmp_path, "11111111-1111-1111-1111-111111111111",
        user_messages=["alive"],
    )
    _make_session_with_events(
        tmp_path, "22222222-2222-2222-2222-222222222222",
        user_messages=["doomed"],
    )
    sessions = load_sessions(tmp_path)
    for s in sessions:
        index.upsert_session(s)

    # GC keeping only the first session should drop the second.
    removed = index.gc(["11111111-1111-1111-1111-111111111111"])
    assert removed == 1
    assert index.search("doomed") == []
    assert index.search("alive")


def test_malformed_query_returns_empty(index: SearchIndex):
    # FTS5 chokes on bare quotes; the wrapper must catch it.
    assert index.search('"""') == []
    assert index.search("") == []


def test_build_match_expr_adds_prefix_wildcards():
    expr = SearchIndex.build_match_expr("fork sessions")
    assert "fork*" in expr
    assert "sessions*" in expr


def test_build_match_expr_sanitises_punctuation():
    expr = SearchIndex.build_match_expr('"fork" (sessions)')
    assert '"' not in expr
    assert "(" not in expr


def test_refresh_index_progress_callback(tmp_path: Path, index: SearchIndex):
    for sid in (
        "11111111-1111-1111-1111-111111111111",
        "22222222-2222-2222-2222-222222222222",
    ):
        _make_session_with_events(tmp_path, sid, user_messages=["hi"])
    sessions = load_sessions(tmp_path)

    seen: list[tuple[int, int]] = []

    def cb(done: int, total: int, _sid: str) -> None:
        seen.append((done, total))

    n = refresh_index(sessions, index, progress_cb=cb)
    assert n == 2
    assert seen == [(1, 2), (2, 2)]
    # Re-running is idempotent: nothing stale, no progress callbacks.
    seen.clear()
    n = refresh_index(sessions, index, progress_cb=cb)
    assert n == 0
    assert seen == []
