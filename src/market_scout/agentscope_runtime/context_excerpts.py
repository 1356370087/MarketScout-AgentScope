"""Bounded extractive previews and line navigation over the same authorized artifact."""

from bisect import bisect_right
from collections import Counter
import json
from math import log
import re

from market_scout.quality.planning import research_terms


def text_view(value):
    """Expose logical newlines in serialized tool outputs. The original wire object stays intact."""
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(value)
            except ValueError:
                return value
            if isinstance(decoded, (dict, list)):
                return text_view(decoded)
        return value
    if isinstance(value, list):
        return "\n".join(text_view(item) for item in value)
    if not isinstance(value, dict):
        return str(value)
    if "block" in value and "sequence_no" in value:
        return text_view(value["block"])
    kind = value.get("type")
    if kind == "text" and "text" in value:
        return text_view(value["text"])
    if kind == "tool_call" and "input" in value:
        return text_view(value["input"])
    if kind == "tool_result" and "output" in value:
        return text_view(value["output"])
    if kind == "data":
        return f"[{value.get('name') or 'media'}]"
    return "\n".join(
        f"{key}: {text_view(item)}" for key, item in value.items() if key != "_message"
    )


def assignment_text(state):
    authority = state.middle_context.get("research_context_authority", {})
    return " ".join(
        filter(
            None,
            [
                str(authority.get("assignment") or ""),
                *(p.get("text") for p in authority.get("user_constraints", [])),
                *(
                    m.get_text_content()
                    for m in state.context
                    if m.role == "user" and m.metadata.get("research_protected")
                ),
            ],
        )
    )


def ranked_preview(block, objective, *, raw=False):
    """Pick verbatim source passages using only the task and payload, never expected answers."""
    text = block if raw else text_view(block)
    wanted = research_terms(objective)
    spans = []
    frequency = Counter()
    offset = 0
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        body = line.rstrip("\r\n")
        for start in range(0, len(body), 184):
            excerpt = body[start : start + 224]
            if not excerpt.strip():
                continue
            terms = research_terms(excerpt) & wanted
            frequency.update(terms)
            spans.append((number, offset + start, excerpt, terms))
            if start + 224 >= len(body):
                break
        offset += len(line)
    if not spans:
        return {"excerpts": [], "length": len(text)}
    weights = {
        term: log((1 + len(spans)) / (freq + 0.5)) for term, freq in frequency.items()
    }
    order = sorted(
        range(len(spans)), key=lambda i: -sum(weights[t] for t in sorted(spans[i][3]))
    )
    chosen = []
    # When several rows have the same vocabulary, retain only one before choosing
    # another location. A head/middle/tail fallback also covers opaque payloads.
    seen = set()
    for i in order:
        terms = frozenset(spans[i][3])
        if terms and terms not in seen:
            chosen.append(i)
            seen.add(terms)
        if len(chosen) == 3:
            break
    for i in (0, len(spans) // 2, len(spans) - 1):
        if len(chosen) == 3:
            break
        if i not in chosen:
            chosen.append(i)
    return {
        "length": len(text),
        "excerpts": [
            {"line": spans[i][0], "offset": spans[i][1], "text": spans[i][2]}
            for i in sorted(chosen)
        ],
    }


def located_page(payload, reference, *, query=None, line=None, offset=0, limit=4096):
    """One-based lines and zero-based character offsets in the logical text view."""
    if line is not None and line < 1:
        raise ValueError("context line must be positive")
    if query is not None and (not query.strip() or len(query) > 256):
        raise ValueError("context query must contain 1 to 256 characters")
    text = text_view(payload)
    starts = [0, *(m.end() for m in re.finditer(r"\r\n|\r|\n", text))]
    start = max(
        offset,
        starts[line - 1] if line and line <= len(starts) else len(text) if line else 0,
    )
    page = {
        "reference": reference,
        "view": "text",
        "total_lines": len(starts),
        "content": "",
        "next_offset": None,
    }
    if query is None:
        end = min(len(text), start + limit)
        return {
            **page,
            "line": bisect_right(starts, min(start, len(text))),
            "offset": start,
            "content": text[start:end],
            "next_offset": end if end < len(text) else None,
        }
    excerpts, matches = [], []
    consumed = 0
    for match in re.compile(re.escape(query), re.IGNORECASE).finditer(text, start):
        if len(matches) >= 6 or consumed >= limit:
            page["next_offset"] = match.start()
            break
        n = bisect_right(starts, match.start())
        lo = max(starts[n - 1], match.start() - min(80, (limit - consumed) // 4))
        hi = min(
            starts[n] if n < len(starts) else len(text),
            match.end() + 160,
            lo + limit - consumed,
        )
        excerpt = text[lo:hi].rstrip("\r\n")
        excerpts.append(excerpt)
        matches.append({"line": n, "offset": match.start(), "excerpt_offset": lo})
        consumed += len(excerpt) + 1
    return {**page, "content": "\n".join(excerpts), "matches": matches}
