"""Capacity for authenticated first-party resource introspection."""

import hmac
import os


def introspection_bucket(endpoint, client_id, password, key, ordinary_limit):
    if endpoint == "introspect" and client_id == "marketscout-resource" and isinstance(password, str):
        configured = os.environ.get("MARKETSCOUT_OIDC_RESOURCE_SECRET")
        if configured and hmac.compare_digest(password.encode(), configured.encode()):
            return key + ":verified-resource", int(
                os.environ.get("RUOYI_INTROSPECTION_PER_MINUTE", "600")
            )
    return key, ordinary_limit
