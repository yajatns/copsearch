"""Extract searchable messages from a normalized Copilot session.

This module is the "what to index" half of full-text search; the storage and
query half lives in :mod:`copsearch.search_index`.

Design notes
------------
* We index from the *normalized* event stream (via :mod:`copsearch.cache`), not
  the raw ``events.jsonl``. That gives us free reuse of the on-disk normalized
  cache and a stable schema to traverse.
* Each turn becomes one or more rows in the FTS table. Short rows rank better
  under BM25 and make future snippet highlighting straightforward.
* We aggressively drop content that bloats the index without adding signal:
  bash stdout, ``view`` tool results, base64 blobs, and anything past the first
  ``ASSISTANT_TRUNCATE`` characters of an assistant turn (long answers are
  usually code blocks).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import NamedTuple

from copsearch.normalize import NormalizedSession, ToolCall, Turn

# Cap on how much of an assistant turn we feed to the indexer. Long answers
# are almost always code blocks or tool output dumps that add noise without
# helping recall.
ASSISTANT_TRUNCATE: int = 500

# Cap on a single tool-call row. Big enough for "edit <path>" + a short snippet.
TOOL_TRUNCATE: int = 200

# Tools whose result_content is huge raw output — index only the request side.
_NO_RESULT_TOOLS: frozenset[str] = frozenset(
    {
        "bash",
        "view",
        "grep",
        "glob",
        "playwright-browser_snapshot",
        "playwright-browser_take_screenshot",
    }
)

# Matches base64-looking runs ≥40 chars. Strips them so we don't pollute the
# FTS index with token noise (every base64 char becomes a token under porter).
_BASE64_RE = re.compile(r"[A-Za-z0-9+/=]{40,}")


class Message(NamedTuple):
    """One row destined for the FTS index."""

    kind: str  # 'user' | 'assistant' | 'tool' | 'plan' | 'meta'
    content: str


def _clean(text: str) -> str:
    """Strip base64 blobs and collapse whitespace."""
    if not text:
        return ""
    text = _BASE64_RE.sub(" ", text)
    return " ".join(text.split())


def _format_tool(call: ToolCall) -> str:
    """Build a single FTS-friendly string for a tool invocation.

    Format: ``<tool_name> <first-arg-value-snippet> [-> <result-snippet>]``.

    The first arg is usually the most identifying piece (the file path for
    ``edit``, the pattern for ``grep``, the URL for ``web_fetch``). The
    result is included only for tools whose output is information-bearing
    rather than raw stdout.
    """
    parts = [call.name]
    if call.arguments:
        first_key = next(iter(call.arguments))
        first_val = call.arguments[first_key]
        if isinstance(first_val, (str, int, float)):
            parts.append(str(first_val))
        elif isinstance(first_val, (list, tuple)) and first_val:
            parts.append(str(first_val[0]))
    if call.file_paths:
        parts.extend(call.file_paths[:3])
    if (
        call.has_result
        and call.name not in _NO_RESULT_TOOLS
        and call.result_content
    ):
        parts.append(call.result_content[:TOOL_TRUNCATE])
    if call.intent:
        parts.append(call.intent)
    return _clean(" ".join(parts))


def _iter_turn_messages(turn: Turn) -> Iterator[Message]:
    if turn.kind == "user":
        text = _clean(turn.user_text)
        if text:
            yield Message("user", text)
    elif turn.kind == "assistant":
        text = _clean(turn.assistant_text)
        if text:
            yield Message("assistant", text[:ASSISTANT_TRUNCATE])
        for call in turn.tool_calls:
            row = _format_tool(call)
            if row:
                yield Message("tool", row)
    # System turns (session_start / shutdown / skill_invoked) carry no
    # user-authored text worth indexing.


def iter_messages(normalized: NormalizedSession) -> Iterator[Message]:
    """Yield every FTS row for one normalized session.

    Order: meta → plan → turns (in chronological order).
    """
    meta = normalized.meta
    if meta.summary:
        yield Message("meta", _clean(meta.summary))
    if meta.has_plan and meta.plan_text:
        yield Message("plan", _clean(meta.plan_text))

    for turn in normalized.turns:
        yield from _iter_turn_messages(turn)
