"""Project retrieved excerpts into the existing research evidence contract."""

import hashlib
import re


def source_excerpt(text: str, maximum: int, query: str = "") -> str:
    """Return a contiguous source window, preserving verifiable quotation text."""
    if len(text) <= maximum:
        return text
    lowered = text.casefold()
    terms = sorted(set(re.findall(r"[\w-]{3,}", query.casefold())), key=len, reverse=True)
    hit = next((lowered.index(term) for term in terms if term in lowered), 0)
    start = max(0, min(hit - maximum // 4, len(text) - maximum))
    return text[start:start + maximum]


def _build_local_record(item: dict) -> dict:
    segment = str(item.get("segment_id") or item.get("chunk_id"))
    excerpt = source_excerpt(str(item["text"]).strip(), 1600, str(item.get("match_excerpt") or ""))
    uri = f"/documents/{item['document_id']}?chunk={segment}"
    return {
        "evidence_id": "ev-local-" + hashlib.sha256(f"{segment}:{excerpt}".encode()).hexdigest()[:20],
        "claim": str(item.get("heading") or excerpt)[:600], "supporting_excerpt": excerpt,
        "document_id": str(item["document_id"]), "chunk_id": segment,
        "generation_id": str(item["generation_id"]), "unit_id": item.get("unit_id"),
        "locator": item.get("locator") or {}, "source_url": uri, "source_uri": uri,
        "source_title": item["filename"], "source_type": "local_document",
        "source_authority": 0.0, "confidence": None, "security_status": "accepted",
        "retrieval_score": item.get("score"), "relevance": item.get("relevance"),
    }


def document_evidence(results):
    """Keep retrieval rank separate from unassessed factual confidence.

    Register both primary segments and any adjacent context segments actually
    returned to the researcher so citations from context_before/context_after
    remain verifiable by the quality handoff gate.
    """
    records = []
    seen_ids: set[str] = set()
    seen_segments: set[tuple[str, str]] = set()
    for item in results:
        record = _build_local_record(item)
        if record["evidence_id"] not in seen_ids:
            seen_ids.add(record["evidence_id"])
            seen_segments.add((record["document_id"], record["chunk_id"]))
            records.append(record)
    for item in results:
        for neighbor in item.get("neighbor_segments") or ():
            if not isinstance(neighbor, dict) or not str(neighbor.get("text") or "").strip():
                continue
            seg_key = (str(neighbor.get("document_id") or item["document_id"]), str(neighbor.get("segment_id") or neighbor.get("chunk_id") or ""))
            if not seg_key[1] or seg_key in seen_segments:
                continue
            record = _build_local_record({
                "document_id": item["document_id"],
                "generation_id": item["generation_id"],
                "filename": item["filename"],
                **neighbor,
            })
            if record["evidence_id"] not in seen_ids:
                seen_ids.add(record["evidence_id"])
                seen_segments.add(seg_key)
                records.append(record)
    return records
