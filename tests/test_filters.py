"""Tests for session filtering."""

from pathlib import Path

import yaml

from copsearch.filters import filter_sessions
from copsearch.session import load_sessions


def _make_session_dir(tmp_path: Path, session_id: str, **kwargs) -> Path:
    d = tmp_path / session_id
    d.mkdir()
    (d / "checkpoints").mkdir()
    (d / "files").mkdir()
    data = {
        "id": session_id,
        "cwd": str(tmp_path / kwargs.get("project_name", "project")),
        "summary_count": 0,
        "created_at": "2026-04-10T10:00:00Z",
        "updated_at": "2026-04-10T12:00:00Z",
        **{k: v for k, v in kwargs.items() if k != "project_name"},
    }
    (d / "workspace.yaml").write_text(yaml.dump(data))
    if "plan_text" in kwargs:
        (d / "plan.md").write_text(kwargs["plan_text"])
    return d


def test_filter_by_project(tmp_path: Path):
    _make_session_dir(tmp_path, "s1", cwd="/a/webapp")
    _make_session_dir(tmp_path, "s2", cwd="/a/api-server")
    _make_session_dir(tmp_path, "s3", cwd="/a/webapp")

    sessions = load_sessions(tmp_path)
    result = filter_sessions(sessions, project="webapp")
    assert len(result) == 2
    assert all("webapp" in s.cwd for s in result)


def test_filter_by_branch_glob(tmp_path: Path):
    _make_session_dir(tmp_path, "s1", branch="feat/parser-v2")
    _make_session_dir(tmp_path, "s2", branch="main")
    _make_session_dir(tmp_path, "s3", branch="feat/dark-mode")

    sessions = load_sessions(tmp_path)
    result = filter_sessions(sessions, branch="feat/*")
    assert len(result) == 2
    assert all(s.branch.startswith("feat/") for s in result)


def test_filter_by_since(tmp_path: Path):
    _make_session_dir(tmp_path, "old", updated_at="2020-01-01T00:00:00Z")
    _make_session_dir(tmp_path, "new", updated_at="2026-04-10T00:00:00Z")

    sessions = load_sessions(tmp_path)
    result = filter_sessions(sessions, since="2026-01-01")
    assert len(result) == 1
    assert result[0].id == "new"


def test_filter_by_query(tmp_path: Path):
    _make_session_dir(tmp_path, "s1", summary="PDF parser throughput test")
    _make_session_dir(tmp_path, "s2", summary="Dark mode CSS improvements")
    _make_session_dir(tmp_path, "s3", summary="parser OCR hash fix")

    sessions = load_sessions(tmp_path)
    result = filter_sessions(sessions, query="parser")
    assert len(result) == 2


def test_filter_combined(tmp_path: Path):
    _make_session_dir(tmp_path, "s1", cwd="/a/webapp", branch="feat/search", summary="search test")
    _make_session_dir(tmp_path, "s2", cwd="/a/webapp", branch="main", summary="other")
    _make_session_dir(
        tmp_path, "s3", cwd="/a/api-server",
        branch="feat/search", summary="search fix",
    )

    sessions = load_sessions(tmp_path)
    result = filter_sessions(sessions, project="webapp", branch="feat/*", query="search")
    assert len(result) == 1
    assert result[0].id == "s1"


def test_filter_empty_returns_all(tmp_path: Path):
    _make_session_dir(tmp_path, "s1")
    _make_session_dir(tmp_path, "s2")

    sessions = load_sessions(tmp_path)
    result = filter_sessions(sessions)
    assert len(result) == 2


def test_query_searches_plan_text(tmp_path: Path):
    _make_session_dir(
        tmp_path, "s1", summary="Some session", plan_text="# Fix OAuth token refresh"
    )
    _make_session_dir(tmp_path, "s2", summary="Other session")

    sessions = load_sessions(tmp_path)
    result = filter_sessions(sessions, query="OAuth")
    assert len(result) == 1
    assert result[0].id == "s1"


def test_throwaway_only_filter(tmp_path: Path):
    _make_session_dir(tmp_path, "keep-1")
    _make_session_dir(tmp_path, "toss-1", throwaway=True)
    _make_session_dir(tmp_path, "toss-2", throwaway=True)

    sessions = load_sessions(tmp_path)
    result = filter_sessions(sessions, throwaway_only=True)
    assert len(result) == 2
    assert all(s.throwaway for s in result)

    result_all = filter_sessions(sessions)
    assert len(result_all) == 3


def test_search_index_ranks_results(tmp_path: Path):
    """When a SearchIndex is supplied, query path uses FTS ranking."""
    from copsearch.search_index import SearchIndex

    _make_session_dir(tmp_path, "11111111-1111-1111-1111-111111111111", summary="hello")
    _make_session_dir(tmp_path, "22222222-2222-2222-2222-222222222222", summary="world")

    # Synthesize events.jsonl so the indexer has user text to consume.
    (tmp_path / "11111111-1111-1111-1111-111111111111" / "events.jsonl").write_text(
        '{"type":"user.message","data":{"content":"fix the funeth driver"}}\n'
    )
    (tmp_path / "22222222-2222-2222-2222-222222222222" / "events.jsonl").write_text(
        '{"type":"user.message","data":{"content":"update readme"}}\n'
    )

    sessions = load_sessions(tmp_path)
    index = SearchIndex(tmp_path / "index.db")
    for s in sessions:
        index.upsert_session(s)

    result = filter_sessions(sessions, query="funeth", search_index=index)
    assert len(result) == 1
    assert result[0].id == "11111111-1111-1111-1111-111111111111"


def test_search_index_falls_back_to_substring(tmp_path: Path):
    """If FTS returns no hits, substring match still runs."""
    from copsearch.search_index import SearchIndex

    _make_session_dir(tmp_path, "11111111-1111-1111-1111-111111111111", summary="OAuth refresh")
    sessions = load_sessions(tmp_path)
    index = SearchIndex(tmp_path / "index.db")
    # Empty index — FTS returns nothing → fallback substring path finds via summary.
    result = filter_sessions(sessions, query="oauth", search_index=index)
    assert len(result) == 1
