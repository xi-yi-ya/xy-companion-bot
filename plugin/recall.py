"""Locate supporting text in small chunks and expand to adjacent source blocks."""

import re

from .token_counting import split_text, tokens

PARENT_CHARS = 900
CHILD_CHARS = 360
CHILD_STEP = 300
NEIGHBORS = 2


def small_chunks(content):
    for start in range(0, len(content), CHILD_STEP):
        parent = start // PARENT_CHARS
        end = min(start + CHILD_CHARS, (parent + 1) * PARENT_CHARS)
        yield start, content[start:end], parent


def locate(content, query, keywords, semantic_chunk=None):
    """An exact phrase wins, then a semantic hit, then local keyword coverage."""
    exact = re.search(re.escape(query), content, re.IGNORECASE) if query else None
    if exact:
        return exact.start()
    if semantic_chunk is not None:
        return semantic_chunk * CHILD_STEP
    best = (-1, 0)
    for offset, fragment, _ in small_chunks(content):
        folded = fragment.lower()
        positions = [folded.find(needle) for needle in keywords if needle in folded]
        if len(positions) > best[0]:
            best = len(positions), offset + min(positions, default=0)
    return best[1]


def memory_window(content, hit, budget):
    """Keep the hit block and as many whole adjacent blocks as the budget permits."""
    center = hit // PARENT_CHARS
    first = max(0, center - NEIGHBORS)
    end = min(len(content), (center + NEIGHBORS + 1) * PARENT_CHARS)
    start = first * PARENT_CHARS
    if tokens(content[start:end]) <= budget:
        return start, end

    start, end = center * PARENT_CHARS, min(len(content), (center + 1) * PARENT_CHARS)
    if tokens(content[start:end]) > budget:
        # A constrained prompt still needs to include the matching portion.
        start = hit
        end = start + len(split_text(content[start:end], max(1, budget))[0])
        return start, end

    for _ in range(NEIGHBORS):
        left = max(0, start - PARENT_CHARS)
        if tokens(content[left:end]) <= budget:
            start = left
        right = min(len(content), end + PARENT_CHARS)
        if tokens(content[start:right]) <= budget:
            end = right
    return start, end


def history_block(row, start, end):
    item = {k: row[k] for k in ("id", "role", "conversation_id")}
    item.update(content=row["content"][start:end], created_at=str(row["created_at"]))
    if start or end < len(row["content"]):
        item.update(excerpt=True, source_start=start, source_end=end)
    return item


def side_blocks(rows, selected, edge, *, before):
    """Yield at most two blocks, from nearest to farthest on this side."""
    rows = [(selected, edge), *((row, len(row["content"]) if before else 0) for row in rows)]
    count = 0
    for row, offset in rows:
        size = len(row["content"])
        while count < NEIGHBORS and (offset > 0 if before else offset < size):
            start = (offset - 1) // PARENT_CHARS * PARENT_CHARS if before else offset
            end = offset if before else min(size, start + PARENT_CHARS)
            yield history_block(row, start, end)
            count += 1
            offset = start if before else end
