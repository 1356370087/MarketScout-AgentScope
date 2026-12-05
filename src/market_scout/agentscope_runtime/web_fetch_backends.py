"""Run-bound external extraction and governed browser rendering adapters."""

from __future__ import annotations

import asyncio
import json
import re

import aiohttp
import httpx

from market_scout.agentscope_runtime.mcp import _extract_browser_header_metadata
from market_scout.agentscope_runtime.search_providers import (
    SearchProviderError,
    candidate,
    deepseek_request,
    source_allowed,
)
from market_scout.configuration import Configuration
from market_scout.documents.contracts import SourceMode, selection_from_config
from market_scout.models.resolution import resolve_named_api_key
from market_scout.sandbox.egress_context import authorize_url, egress_authorizer
from market_scout.security.network import (
    PublicWebResolver,
    validate_public_http_url,
)
from market_scout.web.extraction import text_document
from market_scout.web.fetching import _robots_allowed


def _strict_source_scope_active(url: str, config: dict) -> bool:
    """Return True when the run enforces an explicit or official-only source scope."""
    selection = selection_from_config(config)
    if selection.mode is SourceMode.SPECIFIC:
        return True
    contract = config.get("metadata", {}).get("coverage_contract")
    if not contract:
        return False
    from market_scout.evidence import SourceScopeStatus, classify_evidence_source

    decision = classify_evidence_source({"source_url": url}, contract)
    return decision.source_scope_status is not SourceScopeStatus.NOT_CONSTRAINED


async def tavily_extract(url, client_factory, config=None):
    """Extract using the active run's credentials, returning a normalized document."""
    config = config or {}
    if (
        egress_authorizer.get() is not None
        and await authorize_url(url, "external.extract", consume=True) != "allow"
    ):
        raise PermissionError("external_extract_not_allowed")
    max_bytes = Configuration.from_runnable_config(config).html_max_bytes
    client = client_factory(config)
    if type(client).__name__ == "AsyncTavilyClient" and getattr(client, "api_key", None):
        base_url = str(getattr(client, "base_url", "https://api.tavily.com") or "https://api.tavily.com").rstrip("/")
        headers = dict(getattr(client, "headers", None) or {})
        headers.setdefault("Authorization", f"Bearer {client.api_key}")
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as http_client:
            async with http_client.stream(
                "POST",
                f"{base_url}/extract",
                headers=headers,
                json={"urls": [url], "format": "markdown"},
            ) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        raise SearchProviderError("response_too_large")
                result = json.loads(body)
    else:
        result = await client.extract(urls=[url], format="markdown")
    rows = result.get("results") or []
    if not rows or not str(rows[0].get("raw_content") or "").strip():
        return None
    row = rows[0]
    raw_content = str(row["raw_content"])
    if len(raw_content.encode("utf-8")) > max_bytes:
        raise SearchProviderError("response_too_large")
    reported_url = str(row.get("url") or "").strip()
    source = candidate("direct", url, str(row.get("title") or url), "", 1, "direct")
    return text_document(
        source,
        raw_content,
        reported_url or url,
        "text/markdown",
        "tavily_extract",
        final_url_verified=bool(reported_url),
    )


async def firecrawl_extract(url, config, resources):
    """Resolve the current run key rather than a detached optional argument."""
    key = resolve_named_api_key("FIRECRAWL_API_KEY", config)
    if not key:
        raise SearchProviderError("missing_credential")
    endpoint = "https://api.firecrawl.dev/v1/scrape"
    if (
        egress_authorizer.get() is not None
        and await authorize_url(endpoint, "external.extract", consume=True) != "allow"
    ):
        raise PermissionError("external_service_not_allowed")
    client = resources.client("firecrawl", config)
    async with client.stream(
        "POST",
        endpoint,
        headers={"Authorization": f"Bearer {key}"},
        json={"url": url, "formats": ["markdown"]},
    ) as response:
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > Configuration.from_runnable_config(config).html_max_bytes:
                raise SearchProviderError("response_too_large")
        data = json.loads(body).get("data") or {}
    content = str(data.get("markdown") or "")
    if not content.strip():
        return None
    metadata = data.get("metadata") or {}
    reported_url = str(metadata.get("sourceURL") or "").strip()
    source = candidate(
        "direct", url, str(metadata.get("title") or url), "", 1, "direct"
    )
    return text_document(
        source,
        content,
        reported_url or url,
        "text/markdown",
        "firecrawl",
        final_url_verified=bool(reported_url),
    )


async def deepseek_fetch(url, config, resources):
    """Fetch Markdown through DeepSeek's standalone, model-free endpoint."""
    endpoint = "https://api.deepseek.com/v1/tools/fetch"
    if (
        egress_authorizer.get() is not None
        and await authorize_url(endpoint, "external.extract", consume=True) != "allow"
    ):
        raise PermissionError("external_service_not_allowed")
    data = await deepseek_request(
        endpoint,
        {"url": url},
        config,
        resources,
        max_bytes=Configuration.from_runnable_config(config).html_max_bytes,
    )
    content = data.get("content")
    if not isinstance(content, str):
        raise SearchProviderError("invalid_provider_response")
    if not content.strip():
        return None
    source = candidate("direct", url, str(data.get("title") or url), "", 1, "direct")
    # The Fetch schema contains only title/content; it does not expose redirects.
    return text_document(
        source,
        content,
        url,
        "text/markdown",
        "deepseek",
        final_url_verified=False,
    )


def _browser_step_metadata(tool_result, *, allow_header_fallback: bool = True) -> dict:
    """Read structured browser metadata first; never parse untrusted page body text."""
    metadata = getattr(tool_result, "metadata", None)
    if isinstance(metadata, dict) and isinstance(metadata.get("browser"), dict):
        return dict(metadata["browser"])
    if allow_header_fallback:
        return _extract_browser_header_metadata(str(getattr(tool_result, "output", "") or ""))
    return {}


class BrowserRenderer:
    """Serialize navigation and snapshot on one authorized browser MCP session."""

    def __init__(self, tools, config):
        self.tools = {tool.name: tool for tool in tools}
        self.config = config
        self.lock = asyncio.Lock()

    async def _validate_browser_url(self, candidate_url: str) -> None:
        if not source_allowed(candidate_url, self.config):
            raise PermissionError("source_scope_denied")
        await validate_public_http_url(candidate_url)
        if (
            egress_authorizer.get() is not None
            and await authorize_url(candidate_url) != "allow"
        ):
            raise PermissionError("browser_redirect_not_allowed")

    async def __call__(self, url):
        from market_scout.tools.base import ToolEffect
        from market_scout.tools.governance import (
            AgentRole,
            execute_governed_tool_call_native,
        )

        names = {"browser_navigate", "browser_snapshot"}
        if not names.issubset(self.tools) or any(
            self.tools[n].effect is not ToolEffect.READ_ONLY for n in names
        ):
            raise SearchProviderError("browser_tools_unavailable")
        role = AgentRole(
            self.config.get("metadata", {}).get("tool_role", "researcher")
        )
        operation_id = self.config.get("metadata", {}).get("tool_operation_id")
        async with self.lock:
            nav_exec = await execute_governed_tool_call_native(
                {"name": "browser_navigate", "id": "browser_navigate", "args": {"url": url}},
                self.tools,
                role,
                self.config,
                allowed_tools=names,
                apply_retry=False,
                operation_id=operation_id,
            )
            if nav_exec.error:
                raise PermissionError("browser_" + nav_exec.error.error_type.value)
            nav_meta = _browser_step_metadata(nav_exec.result, allow_header_fallback=True)
            nav_url = str(nav_meta.get("final_url") or "").strip()
            if not nav_url:
                raise SearchProviderError("browser_final_url_missing")
            # Validate navigation landing URL before capturing DOM snapshot.
            await self._validate_browser_url(nav_url)

            snap_exec = await execute_governed_tool_call_native(
                {"name": "browser_snapshot", "id": "browser_snapshot", "args": {}},
                self.tools,
                role,
                self.config,
                allowed_tools=names,
                apply_retry=False,
                operation_id=operation_id,
            )
            if snap_exec.error:
                raise PermissionError("browser_" + snap_exec.error.error_type.value)
            snap_output = str(snap_exec.result.output)
            snap_meta = _browser_step_metadata(snap_exec.result, allow_header_fallback=True)

        nav_id = nav_meta.get("navigation_id")
        snap_nav_id = snap_meta.get("navigation_id")
        if nav_id and snap_nav_id and nav_id != snap_nav_id:
            raise SearchProviderError("browser_navigation_mismatch")

        final_url = nav_url
        final_url_verified = bool(nav_meta.get("verified", True))
        snap_url = str(snap_meta.get("final_url") or "").strip()
        if snap_url and snap_url != nav_url:
            await self._validate_browser_url(snap_url)
            final_url = snap_url
            final_url_verified = final_url_verified and bool(
                snap_meta.get("verified", True)
            )
        if not final_url_verified and _strict_source_scope_active(final_url, self.config):
            raise PermissionError("unverified_final_url_in_strict_scope")
        title = str(
            snap_meta.get("page_title") or nav_meta.get("page_title") or url
        ).strip()
        source = candidate("direct", url, title or url, "", 1, "direct")
        return text_document(
            source,
            snap_output,
            final_url,
            "text/plain",
            "playwright_mcp",
            final_url_verified=final_url_verified,
        )


def configured_fetch_backends(config, settings, resources, browser_tools=()):
    """Build the same credential- and policy-bound adapters for both web tools."""
    cfg = Configuration.from_runnable_config(config)
    renderer = BrowserRenderer(browser_tools, config)

    async def gate(url):
        if not source_allowed(url, config):
            raise PermissionError("source_scope_denied")
        if (
            egress_authorizer.get() is not None
            and await authorize_url(url, "tool.egress", consume=True) != "allow"
        ):
            raise PermissionError("egress_not_allowed")
        # Authorization precedes DNS and robots requests even for remote extraction.
        try:
            await validate_public_http_url(url)
        except ValueError as exc:
            raise PermissionError("unsafe_url") from exc
        if settings.respect_robots_txt:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=settings.timeout_seconds),
                connector=aiohttp.TCPConnector(resolver=PublicWebResolver()),
            ) as session:
                if not await _robots_allowed(session, url, settings):
                    raise PermissionError("robots_disallowed")

    async def invoke(name, url):
        if name == "playwright" and (
            not cfg.browser_mcp_enabled or not cfg.browser_render_fallback_enabled
        ):
            raise SearchProviderError("browser_render_disabled")
        if name != "playwright" and name not in cfg.external_extract_backends:
            raise SearchProviderError("extractor_disabled")
        # Check availability before incurring any target network requests.
        if name == "tavily_extract":
            resources.client("tavily", config)
        if name == "firecrawl" and not resolve_named_api_key(
            "FIRECRAWL_API_KEY", config
        ):
            raise SearchProviderError("missing_credential")
        if name == "deepseek" and not resolve_named_api_key("DEEPSEEK_API_KEY", config):
            raise SearchProviderError("missing_credential")
        if name == "playwright" and not {
            "browser_navigate",
            "browser_snapshot",
        }.issubset(renderer.tools):
            raise SearchProviderError("browser_tools_unavailable")
        await gate(url)
        if name == "playwright":
            return await renderer(url)
        if name == "tavily_extract":
            if (
                egress_authorizer.get() is not None
                and await authorize_url(
                    "https://api.tavily.com/extract", "external.extract", consume=True
                )
                != "allow"
            ):
                raise PermissionError("external_service_not_allowed")
            document = await tavily_extract(
                url, lambda current: resources.client("tavily", current), config
            )
        elif name == "deepseek":
            document = await deepseek_fetch(url, config, resources)
        else:
            document = await firecrawl_extract(url, config, resources)
        if document is not None:
            if not document.final_url_verified and _strict_source_scope_active(
                document.final_url, config
            ):
                raise PermissionError("unverified_final_url_in_strict_scope")
            if not source_allowed(document.final_url, config):
                raise PermissionError("source_scope_denied")
            await validate_public_http_url(document.final_url)
            if (
                egress_authorizer.get() is not None
                and await authorize_url(document.final_url) != "allow"
            ):
                raise PermissionError("external_redirect_not_allowed")
        return document

    return {
        name: (lambda url, name=name: invoke(name, url))
        for name in cfg.fetch_backend_order
        if name != "local"
    }
