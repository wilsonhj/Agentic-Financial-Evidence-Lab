"""Keep one result inside the tool output budget (design contract §7.3).

A caller's ``limit`` or ``top_k`` is a maximum. A page that would be too large
ends early: paged tools return ``next_cursor``, and search says how many
matches it returned. Sizes depend only on the evidence, so pages still replay.
"""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from typing import Any, Final

from fel_retrieval.evidence import interfaces as i
from fel_retrieval.evidence.citations import MAX_NOTE_CHARS

# JSON bytes. Identifier-heavy JSON runs at about 2.5 bytes per token, so a
# page is near the contract's 8k-token target. Search has no cursor to continue
# with, so it may use more of the 20k-token hard cap.
PAGE_BYTES: Final = 20_000
SEARCH_BYTES: Final = 30_000
OUTLINE_BYTES: Final = 4_000
_LINK_BYTES: Final = 250  # the MCP resource link sent with each item


def json_bytes(value: Any) -> int:
    return len(json.dumps(value, default=str, ensure_ascii=False).encode())


def item_bytes(item: Any) -> int:
    return json_bytes(asdict(item)) + _LINK_BYTES


class Budget:
    """Counts a page's items. The first item always fits, so a page makes progress.

    A caller with items of unbounded size must first skip any that no result can hold.
    """

    def __init__(self, limit: int) -> None:
        self._left = limit
        self._empty = True

    def take(self, size: int) -> bool:
        if size > self._left and not self._empty:
            return False
        self._left -= size
        self._empty = False
        return True


def add_note(note: i.CoverageNote, extra: str) -> i.CoverageNote:
    """Append a sentence. Past the schema's length the new sentence wins."""
    text = f"{note.text} {extra}"
    return replace(note, text=text if len(text) <= MAX_NOTE_CHARS else extra)
