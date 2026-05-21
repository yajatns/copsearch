"""Filtering logic for Copilot sessions."""

from __future__ import annotations

import fnmatch
import re
from datetime import datetime, timedelta, timezone

from copsearch.session import Session

if False:  # pragma: no cover - typing only, avoid runtime circular import
    from copsearch.search_index import SearchIndex


def filter_sessions(
    sessions: list[Session],
    project: str = "",
    branch: str = "",
    since: str = "",
    query: str = "",
    throwaway_only: bool = False,
    search_index: SearchIndex | None = None,
) -> list[Session]:
    """Apply filters to a list of sessions.

    Args:
        sessions: Input session list.
        project: Substring match against project name, repository, or cwd.
        branch: Glob pattern matched against branch name.
        since: Time filter — e.g. '7d', '24h', '30m', or ISO date string.
        query: Space-separated search terms matched against all session text.
        throwaway_only: If True, keep only sessions marked throwaway.
        search_index: Optional FTS5 index. When provided, ``query`` is run
            through the full-text index (matches conversation content, not
            just session metadata) and the results are returned in BM25
            relevance order. Falls back to substring matching when ``None``
            or when the FTS query returns no hits.

    Returns:
        Filtered list of sessions (same order as input, unless ``query``
        is satisfied by ``search_index`` — then BM25 relevance order).
    """
    result = sessions

    if project:
        pat = project.lower()
        result = [
            s
            for s in result
            if pat in s.project.lower() or pat in s.repository.lower() or pat in s.cwd.lower()
        ]

    if branch:
        result = [s for s in result if fnmatch.fnmatch(s.branch, branch)]

    if since:
        cutoff = _parse_since(since)
        if cutoff:
            result = [s for s in result if s.updated_at and s.updated_at >= cutoff]

    if query:
        used_fts = False
        if search_index is not None:
            ranked_ids = search_index.search(query)
            if ranked_ids:
                rank = {sid: i for i, sid in enumerate(ranked_ids)}
                in_results = [s for s in result if s.id in rank]
                if in_results:
                    in_results.sort(key=lambda s: rank[s.id])
                    result = in_results
                    used_fts = True
        if not used_fts:
            terms = query.lower().split()
            result = [s for s in result if all(t in s.searchable for t in terms)]

    if throwaway_only:
        result = [s for s in result if s.throwaway]

    return result


def _parse_since(val: str) -> datetime | None:
    """Parse a relative time string (e.g. '7d') or ISO date into a datetime."""
    m = re.match(r"(\d+)([dhm])", val.lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"d": timedelta(days=n), "h": timedelta(hours=n), "m": timedelta(minutes=n)}
        return datetime.now(timezone.utc) - delta.get(unit, timedelta())
    try:
        dt = datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None
