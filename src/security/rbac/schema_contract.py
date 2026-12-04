"""PostgreSQL schemas for application queries and database migrations."""

# Application identifiers remain valid across the physical row-key migration.
# Alembic and backup tools use the actual public tables, not the compatibility views.
import os

BUSINESS_SCHEMA_HEAD = "0026_ruoyi_identity"
BUSINESS_SEARCH_PATH = "marketscout_compat,public"


def uses_ruoyi() -> bool:
    provider = os.getenv("IAM_IDENTITY_PROVIDER", "legacy").strip()
    if provider not in {"legacy", "ruoyi"}:
        raise ValueError("invalid IAM_IDENTITY_PROVIDER")
    return provider == "ruoyi"


def business_search_path() -> str:
    return "ruoyi," + BUSINESS_SEARCH_PATH if uses_ruoyi() else BUSINESS_SEARCH_PATH
