"""Search providers, web pipeline backends, MCP, skills, and tool governance configuration."""

from __future__ import annotations

import json
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator


class SearchAPI(Enum):
    """Enumeration of available search API providers."""

    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    TAVILY = "tavily"
    BING = "bing"
    BRAVE = "brave"
    DEEPSEEK = "deepseek"
    NONE = "none"


class MCPConfig(BaseModel):
    """Configuration for Model Context Protocol (MCP) servers."""

    url: Optional[str] = Field(
        default=None,
        optional=True,
    )
    """The URL of the MCP server"""
    tools: Optional[List[str]] = Field(
        default=None,
        optional=True,
    )
    """The tools to make available to the LLM"""
    auth_required: Optional[bool] = Field(
        default=False,
        optional=True,
    )
    """Whether the MCP server requires authentication"""
    tool_effects: Dict[str, Literal[
        "read_only",
        "sensitive_read",
        "external_write",
        "local_write",
        "destructive",
    ]] = Field(default_factory=dict)
    """Explicit side-effect classification for every exposed MCP tool."""


class BrowserMCPConfig(BaseModel):
    """Configuration for browser-level MCP exploration tools."""

    transport: Literal["stdio", "streamable_http", "sse", "websocket"] = Field(
        default="stdio",
        optional=True,
    )
    """MCP transport used by the browser server."""
    url: Optional[str] = Field(
        default=None,
        optional=True,
    )
    """Exact MCP endpoint URL for HTTP/SSE/WebSocket transports."""
    command: Optional[str] = Field(
        default="npx",
        optional=True,
    )
    """Executable used for stdio transport."""
    args: Optional[List[str]] = Field(
        default_factory=lambda: ["@playwright/mcp@latest"],
        optional=True,
    )
    """Command arguments used for stdio transport."""
    env: Optional[Dict[str, str]] = Field(
        default=None,
        optional=True,
    )
    """Optional environment variables for stdio transport."""
    tools: Optional[List[str]] = Field(
        default=None,
        optional=True,
    )
    """Required browser tool allowlist. None exposes no browser tools."""
    tool_effects: Dict[str, Literal[
        "read_only",
        "sensitive_read",
        "external_write",
        "local_write",
        "destructive",
    ]] = Field(default_factory=dict)
    """Explicit side-effect classification for every exposed browser tool."""


class WebAndToolsConfigurationMixin(BaseModel):
    """Search, fetch/extract pipeline, browser/MCP, skills, and tool governance fields."""

    max_concurrent_tool_calls: int = Field(default=8, ge=1, le=128)

    max_tool_batch_size: int = Field(default=32, ge=1, le=512)

    gateway_tool_model_max_concurrency: int = Field(
        default=4,
        ge=1,
        le=64,
        description=(
            "Process-wide concurrency limit per model for Gateway tool-side "
            "summarization, reranking, and evidence extraction calls."
        ),
    )

    tool_call_timeout_seconds: float = Field(default=120, gt=0)

    research_tool_call_timeout_seconds: float = Field(
        default=300,
        gt=0,
        description=(
            "Timeout for researcher tools that may include search, fetching, reranking, "
            "and evidence extraction."
        ),
    )

    search_api: SearchAPI = Field(
        default=SearchAPI.TAVILY,
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "tavily",
                "description": "Search API to use for research. NOTE: Make sure your Researcher Model supports the selected search API.",
                "options": [
                    {"label": "Tavily", "value": SearchAPI.TAVILY.value},
                    {"label": "OpenAI Native Web Search", "value": SearchAPI.OPENAI.value},
                    {"label": "Anthropic Native Web Search", "value": SearchAPI.ANTHROPIC.value},
                    {"label": "Bing", "value": SearchAPI.BING.value},
                    {"label": "Brave", "value": SearchAPI.BRAVE.value},
                    {"label": "DeepSeek", "value": SearchAPI.DEEPSEEK.value},
                    {"label": "None", "value": SearchAPI.NONE.value}
                ]
            }
        }
    )

    search_providers: list[SearchAPI] | None = Field(
        default=None,
        description="并行搜索提供商；未填写沿用 search_api，空列表关闭提供商搜索。",
    )

    search_max_concurrency: int = Field(default=4, ge=1, le=16)

    openai_search_model: str | None = Field(
        default=None, description="OpenAI 搜索模型；为空时仅继承同提供商的研究模型。",
    )

    anthropic_search_model: str | None = Field(
        default=None, description="Anthropic 搜索模型；为空时仅继承同提供商的研究模型。",
    )

    @field_validator("search_providers", "fetch_backend_order", "external_extract_backends", mode="before")
    @classmethod
    def parse_web_lists(cls, value):
        """Accept JSON arrays from environment variables as well as API lists."""
        if isinstance(value, str):
            return json.loads(value) if value.strip() else None
        return value

    @field_validator("search_providers")
    @classmethod
    def validate_search_providers(cls, values):
        """Require explicit providers; an empty list disables discovery."""
        if values is None:
            return None
        if SearchAPI.NONE in values:
            raise ValueError("search_providers uses [] to disable search; 'none' is not a provider")
        return list(dict.fromkeys(values))

    @property
    def resolved_search_providers(self) -> list[SearchAPI]:
        """Resolve the explicit list, preserving the legacy single-provider setting."""
        if self.search_providers is not None:
            return list(self.search_providers)
        return [] if self.search_api is SearchAPI.NONE else [self.search_api]

    def search_model(self, provider: str) -> str:
        """Resolve an independently configured, provider-matching search model."""
        explicit = getattr(self, f"{provider}_search_model")
        if explicit:
            return explicit
        model = self.research_model
        if not model or not model.startswith(f"{provider}:"):
            raise ValueError(f"{provider}_search_model_required")
        return model

    max_react_tool_calls: int = Field(
        default=10,
        metadata={
            "x_oap_ui_config": {
                "type": "slider",
                "default": 10,
                "min": 1,
                "max": 30,
                "step": 1,
                "description": "Maximum number of tool calling iterations to make in a single researcher step."
            }
        }
    )

    max_content_length: int = Field(
        default=50000,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 50000,
                "min": 1000,
                "max": 200000,
                "description": "Maximum character length for webpage content before summarization"
            }
        }
    )

    mcp_config: Optional[MCPConfig] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "mcp",
                "description": "MCP server configuration"
            }
        }
    )

    mcp_prompt: Optional[str] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "description": "Any additional instructions to pass along to the Agent regarding the MCP tools that are available to it."
            }
        }
    )

    browser_mcp_enabled: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Enable optional browser-level exploration tools via Playwright MCP.",
            }
        },
    )

    browser_mcp_config: Optional[BrowserMCPConfig] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "object",
                "description": "Playwright MCP connection configuration. Defaults to stdio npx @playwright/mcp@latest when enabled.",
            }
        },
    )

    browser_mcp_prompt: Optional[str] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "description": "Additional researcher instructions for using browser MCP tools.",
            }
        },
    )

    skills: Optional[List[str]] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "array",
                "default": None,
                "description": "Domain skill packs to enable (e.g. medical, legal, finance). Adds curated research/report context. Unknown keys are ignored.",
                "options": [
                    {"label": "Medical", "value": "medical"},
                    {"label": "Legal", "value": "legal"},
                    {"label": "Finance", "value": "finance"},
                ],
            }
        },
    )

    supervisor_tool_whitelist: Optional[List[str]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "array",
                "default": None,
                "description": "If set, only these tool names may be used by the supervisor (main graph). None = all assembled tools allowed."
            }
        }
    )

    researcher_tool_whitelist: Optional[List[str]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "array",
                "default": None,
                "description": "If set, only these tool names may be used by researchers (subgraph). None = all assembled tools allowed."
            }
        }
    )

    supervisor_blocked_origins: Optional[List[str]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "array",
                "default": None,
                "description": "Tool origins blocked for the supervisor. Values: system, search, mcp, provider_native. None = none blocked."
            }
        }
    )

    researcher_blocked_origins: Optional[List[str]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "array",
                "default": None,
                "description": "Tool origins blocked for researchers. Values: system, search, mcp, provider_native. None = none blocked."
            }
        }
    )

    max_tool_retries: int = Field(
        default=3,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 3,
                "min": 0,
                "max": 10,
                "description": "Max retries for retryable tool errors (network/timeout/429/503) using exponential backoff. 0 = no retry. Retry assumes tool idempotency."
            }
        }
    )

    tool_retry_base_delay: float = Field(
        default=1.0,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 1.0,
                "min": 0,
                "max": 60,
                "description": "Base delay in seconds for exponential backoff between tool retries."
            }
        }
    )

    tool_retry_max_delay: float = Field(
        default=30.0,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 30.0,
                "min": 1,
                "max": 300,
                "description": "Maximum delay cap in seconds for tool retry backoff."
            }
        }
    )

    tool_param_constraints: Optional[Dict[str, Dict[str, Dict[str, Any]]]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "object",
                "default": None,
                "description": "Per-tool parameter constraints layered on top of schema checks. Shape: {tool_name: {param: {minItems, maxItems, minLength, maxLength, minimum, maximum}}}. None = no extra constraints."
            }
        }
    )

    role_tool_blacklist: Optional[Dict[str, List[str]]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "object",
                "default": None,
                "description": "Map of user role -> blocked tool names. Applied on top of agent-scope whitelists. None = no role-based tool blocking."
            }
        }
    )

    role_blocked_origins: Optional[Dict[str, List[str]]] = Field(
        default=None,
        optional=True,
        metadata={
            "x_oap_ui_config": {
                "type": "object",
                "default": None,
                "description": "Map of user role -> blocked tool origins. Applied on top of agent-scope origin filters. None = no role-based origin blocking."
            }
        }
    )

    web_pipeline_mode: Literal["legacy", "shadow", "enforced"] = Field(
        default="enforced",
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "enforced",
                "description": "Web evidence pipeline rollout mode.",
                "options": [
                    {"label": "Legacy", "value": "legacy"},
                    {"label": "Shadow", "value": "shadow"},
                    {"label": "Enforced", "value": "enforced"},
                ],
            }
        },
    )

    web_pipeline_shadow_sample_rate: float = Field(default=0.1, ge=0.0, le=1.0)

    web_shadow_fetch_top_k: int = Field(default=2, ge=1, le=8)

    web_shadow_timeout_seconds: float = Field(default=60.0, gt=0, le=300)

    fetch_backend_order: List[str] = Field(
        default_factory=lambda: ["local", "playwright", "tavily_extract", "firecrawl"]
    )

    external_extract_backends: List[str] = Field(
        default_factory=lambda: ["tavily_extract", "firecrawl"]
    )

    @field_validator("fetch_backend_order", "external_extract_backends")
    @classmethod
    def validate_fetch_backends(cls, values, info):
        """Normalize the historical Tavily alias at the configuration boundary."""
        allowed = {"tavily_extract", "firecrawl", "deepseek"}
        if info.field_name == "fetch_backend_order":
            allowed |= {"local", "playwright"}
        normalized = ["tavily_extract" if value == "tavily" else value for value in values]
        if any(value not in allowed for value in normalized):
            raise ValueError(f"unsupported {info.field_name}")
        return list(dict.fromkeys(normalized))

    fetch_top_k: int = Field(default=5, ge=3, le=8)

    web_min_source_authority: float = Field(
        default=0.65,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum authority score required before a web candidate may be fetched "
            "and promoted to report evidence."
        ),
    )

    search_candidate_limit: int = Field(default=20, ge=1, le=100)

    max_fetches_per_researcher: int = Field(default=12, ge=1, le=100)

    max_fetches_per_run: int = Field(default=40, ge=1, le=500)

    fetch_budget_followup_reserve: int | None = Field(
        default=None,
        ge=0,
        le=500,
        description=(
            "Fetch attempts held back from first-wave tasks so later waves "
            "(supplementary evidence) still find budget. None auto-derives "
            "a five-worker baseline from max_fetches_per_researcher and "
            "max_fetches_per_run, scales it with max_concurrent_research_units, "
            "and caps it at half the run budget; 0 disables the headroom."
        ),
    )

    fetch_global_concurrency: int = Field(default=4, ge=1, le=32)

    fetch_per_host_concurrency: int = Field(default=2, ge=1, le=8)

    web_rerank_model: str = Field(default="openai:gpt-4.1-mini")

    web_evidence_model: str = Field(default="openai:gpt-4.1-mini")

    html_max_bytes: int = Field(default=2 * 1024 * 1024, ge=1024)

    pdf_max_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)

    pdf_max_pages: int = Field(default=100, ge=1, le=1000)

    respect_robots_txt: bool = Field(default=True)

    browser_render_fallback_enabled: bool = Field(default=True)

    prompt_injection_protection_enabled: bool = Field(default=True)

    external_content_fail_closed: bool = Field(default=True)

    allow_http_stdio_mcp: bool = Field(default=False)

    require_sensitive_tool_approval: bool = Field(default=True)

    max_external_content_bytes: int = Field(default=1_000_000, ge=1024)

    max_mcp_description_chars: int = Field(default=2_000, ge=64)

    max_tool_description_chars: int = Field(default=2_000, ge=64)

    max_mcp_output_chars: int = Field(default=30_000, ge=256)

    allowed_mcp_servers: list[str] = Field(default_factory=list)

    allowed_model_endpoints: list[str] = Field(default_factory=list)

    @field_validator(
        "supervisor_tool_whitelist",
        "researcher_tool_whitelist",
        "supervisor_blocked_origins",
        "researcher_blocked_origins",
        mode="before",
    )
    @classmethod
    def parse_optional_tool_policy_list(cls, value: Any) -> list[str] | None:
        """Accept JSON arrays or comma-separated tool policy environment values."""
        if value is None or value == "":
            return None
        if isinstance(value, str):
            if value.lstrip().startswith("["):
                parsed = json.loads(value)
                if not isinstance(parsed, list):
                    raise ValueError("tool policy JSON must be an array")
                value = parsed
            else:
                value = value.split(",")
        if not isinstance(value, list | tuple | set):
            raise ValueError("tool policy must be a list or comma-separated string")
        return [str(item).strip() for item in value if str(item).strip()]

    @field_validator("mcp_config", "browser_mcp_config", mode="before")
    @classmethod
    def parse_mcp_config_json(cls, value: Any) -> Any:
        """Allow administrator-owned MCP configuration to come from JSON env vars."""
        if isinstance(value, str):
            parsed = json.loads(value)
            if not isinstance(parsed, dict):
                raise ValueError("MCP configuration JSON must be an object")
            return parsed
        return value

    @field_validator("skills", mode="before")
    @classmethod
    def parse_skills(cls, value: Any) -> Optional[List[str]]:
        """Accept JSON arrays or comma-separated values for enabled skills."""
        if value is None or value == "":
            return None
        if isinstance(value, str):
            if value.lstrip().startswith("["):
                parsed = json.loads(value)
                if not isinstance(parsed, list):
                    raise ValueError("skills JSON value must be an array")
                return parsed
            return [item.strip() for item in value.split(",") if item.strip()]
        return value
