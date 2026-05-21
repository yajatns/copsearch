"""Tests for the FTS5-friendly message extractor."""

from __future__ import annotations

from copsearch.indexer import (
    ASSISTANT_TRUNCATE,
    Message,
    iter_messages,
)
from copsearch.normalize import (
    NormalizedSession,
    SessionMeta,
    ToolCall,
    Turn,
)


def _make_session(turns: list[Turn], **meta_kw) -> NormalizedSession:
    meta = SessionMeta(session_id="s1", **meta_kw)
    return NormalizedSession(meta=meta, turns=turns)


def test_meta_summary_and_plan_emitted_first():
    sess = _make_session(
        turns=[Turn(kind="user", user_text="hello")],
        summary="My great session",
        has_plan=True,
        plan_text="# Plan\n- step 1",
    )
    msgs = list(iter_messages(sess))
    kinds = [m.kind for m in msgs]
    assert kinds[:2] == ["meta", "plan"]
    assert "My great session" in msgs[0].content
    assert "step 1" in msgs[1].content


def test_user_turn_full_content():
    text = "find the bug in the authentication flow " * 50
    sess = _make_session([Turn(kind="user", user_text=text)])
    msgs = [m for m in iter_messages(sess) if m.kind == "user"]
    assert len(msgs) == 1
    # User content must NOT be truncated — it's the most search-worthy text.
    assert msgs[0].content.startswith("find the bug")
    assert len(msgs[0].content) >= len(text) - 10


def test_assistant_truncated():
    long_text = "alpha bravo charlie delta " * 200  # ~5KB
    sess = _make_session([Turn(kind="assistant", assistant_text=long_text)])
    msgs = [m for m in iter_messages(sess) if m.kind == "assistant"]
    assert len(msgs) == 1
    assert len(msgs[0].content) <= ASSISTANT_TRUNCATE + 5


def test_tool_call_formatting():
    call = ToolCall(
        tool_call_id="t1",
        name="edit",
        arguments={"path": "/repo/src/main.py", "old_str": "x", "new_str": "y"},
        intent="Fix a typo",
        has_result=True,
        result_content="ok",
        file_paths=["/repo/src/main.py"],
    )
    sess = _make_session([Turn(kind="assistant", tool_calls=[call])])
    msgs = [m for m in iter_messages(sess) if m.kind == "tool"]
    assert len(msgs) == 1
    content = msgs[0].content
    assert "edit" in content
    assert "main.py" in content
    assert "Fix a typo" in content


def test_noisy_tool_result_skipped():
    """Bash/view/grep results pollute the index — skip the result_content."""
    bash = ToolCall(
        tool_call_id="t2",
        name="bash",
        arguments={"command": "ls /tmp"},
        has_result=True,
        result_content="alpha\nbravo\ncharlie\n" * 1000,
    )
    sess = _make_session([Turn(kind="assistant", tool_calls=[bash])])
    msgs = [m for m in iter_messages(sess) if m.kind == "tool"]
    content = msgs[0].content
    assert "bash" in content
    assert "ls /tmp" in content
    # The huge result body must not be present.
    assert "alpha\nbravo" not in content


def test_base64_stripped():
    """Long base64 runs must be scrubbed so the index doesn't bloat."""
    b64 = "A" * 200  # 200 char run of A's looks like base64
    sess = _make_session(
        [Turn(kind="user", user_text=f"here is data: {b64} please review")]
    )
    msgs = [m for m in iter_messages(sess) if m.kind == "user"]
    assert b64 not in msgs[0].content
    assert "please review" in msgs[0].content


def test_system_turn_skipped():
    sess = _make_session(
        [
            Turn(kind="system", system_kind="session_start"),
            Turn(kind="user", user_text="hi"),
        ]
    )
    kinds = [m.kind for m in iter_messages(sess)]
    assert "system" not in kinds
    assert "user" in kinds


def test_messages_are_namedtuples():
    sess = _make_session([Turn(kind="user", user_text="x")])
    msgs = list(iter_messages(sess))
    assert all(isinstance(m, Message) for m in msgs)
