"""Versioned choices that change the meaning of a durable context projection."""

from importlib.metadata import version
import json
from pathlib import Path

RECENT_GROUPS = 6
REBUILD_INTERVAL = 4


def role_aliases(config):
    from .models import ROLES

    return {
        role: selected
        for role, (field, fallback, _) in ROLES.items()
        if (selected := config.get(field) or config.get(fallback))
    }


def matches_promotion(path, aliases, live_routes):
    """An operator-supplied release only applies while each tested route matches exactly."""
    from .recovery_store import digest

    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return False
    if not isinstance(record, dict):
        return False
    selected = {name: live_routes.get(name) for name in set(aliases.values())}
    return bool(
        record.get("strategy") == "segmented_v2"
        and record.get("study")
        and record.get("policy") == policy_manifest("segmented_v2")
        and record.get("role_aliases") == aliases
        and all(selected.values())
        and record.get("routes") == selected
        and record.get("route_fingerprint") == digest(selected)
    )


def policy_manifest(strategy: str, schema_version: int = 32) -> dict:
    if strategy == "rolling_v1":
        return {
            "strategy": strategy,
            "sdk": version("agentscope"),
            "schema": "native",
            "prompt": "native-research-v1",
        }
    if strategy != "segmented_v2":
        raise ValueError("unknown context compression strategy")
    return {
        "strategy": strategy,
        "sdk": version("agentscope"),
        "schema": "segment-v1",
        "prompt": "research-segment-receipts-v2"
        if schema_version >= 32
        else "research-segment-v1",
        "rebuild": "source-audited-v2",
        "recent_groups": RECENT_GROUPS,
        "rebuild_interval": REBUILD_INTERVAL,
        **(
            {
                "tool_preview": "ranked-source-lines-v1",
                "retrieval": "literal-search-lines-v1",
                "constraints": "grounded-facets-v1",
            }
            if schema_version >= 32
            else {}
        ),
    }
