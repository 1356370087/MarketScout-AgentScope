"""Order only completed siblings of the same parallel tool-call batch."""


def ordered_siblings(messages, historical=None):
    """Operate on wire copies; preserve call order, text, incomplete batches, and unrelated results."""
    previous = {}
    if historical is not None:
        for message in historical:
            for i, block in enumerate(message.get("content") or []):
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    previous[block["id"]] = i
    changed = False
    result = []
    for message in messages:
        blocks = message.get("content")
        if message.get("role") != "assistant" or not isinstance(blocks, list):
            result.append(message)
            continue
        copied = list(blocks)
        i = 0
        while i < len(blocks):
            start = i
            while (
                i < len(blocks)
                and isinstance(blocks[i], dict)
                and blocks[i].get("type") == "tool_call"
            ):
                i += 1
            calls = [b["id"] for b in blocks[start:i]]
            first = i
            while (
                i < len(blocks)
                and isinstance(blocks[i], dict)
                and blocks[i].get("type") == "tool_result"
            ):
                i += 1
            returned = blocks[first:i]
            if (
                len(calls) > 1
                and len(returned) == len(calls)
                and len(set(calls)) == len(calls)
                and {b["id"] for b in returned} == set(calls)
            ):
                if historical is None:
                    rank = {k: j for j, k in enumerate(calls)}
                elif all(k in previous for k in calls):
                    rank = previous
                else:
                    continue
                ordered = sorted(returned, key=lambda b: rank[b["id"]])
                if ordered != returned:
                    copied[first:i] = ordered
                    changed = True
            if start == i:
                i += 1
        result.append({**message, "content": copied})
    return result if changed else messages


def ordered_request(kind, payload, historical=None):
    field = (
        "context"
        if kind == "context:compress"
        else "messages"
        if kind.startswith("model:")
        else None
    )
    if field and isinstance(payload, dict) and isinstance(payload.get(field), list):
        ordered = ordered_siblings(payload[field], historical)
        if ordered is not payload[field]:
            return {**payload, field: ordered}
    return payload
