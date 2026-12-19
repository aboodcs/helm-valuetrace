"""Search over resolved keys. Value search matches the *redacted* preview only."""

from __future__ import annotations

from .analysis import Analysis
from .engine_api import PathKey, path_text


def search_paths(analysis: Analysis, query: str, limit: int = 300) -> list[PathKey]:
    """Substring search over key paths; ``=text`` searches displayed (redacted) values.

    All whitespace-separated tokens must match. Results are ordered by how early
    and how tightly the match sits in the path, then by path.
    """
    query = query.strip()
    if not query:
        return analysis.all_paths[:limit]
    if query.startswith("="):
        needle = query[1:].strip().lower()
        if not needle:
            return []
        hits = [p for p in analysis.leaf_paths if needle in analysis.preview(p, 200).lower()]
        return hits[:limit]
    tokens = query.lower().split()
    scored: list[tuple[int, int, str, PathKey]] = []
    for path in analysis.all_paths:
        text = path_text(path)
        low = text.lower()
        if not all(t in low for t in tokens):
            continue
        leaf = str(path[-1]).lower()
        rank = 0 if leaf == tokens[0] else 1 if leaf.startswith(tokens[0]) else 2
        scored.append((rank, len(text), text, path))
    scored.sort()
    return [p for *_, p in scored[:limit]]
