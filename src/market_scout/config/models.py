"""Model routing, catalog, fallback, token-limit, and circuit-breaker configuration."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


def get_model_compatibility_kwargs(model_name: str) -> dict[str, Any]:
    """Compatibility shim for the shared model-resolution layer."""
    from market_scout.models.resolution import (
        resolve_compatibility_kwargs,
    )

    return resolve_compatibility_kwargs(model_name)


class ModelConfigurationMixin(BaseModel):
    """Model selection, token ceilings, fallback chains, and circuit-breaker fields."""

    max_structured_output_retries: int = Field(
        default=3,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 3,
                "min": 1,
                "max": 10,
                "description": "Maximum number of retries for structured output calls from models"
            }
        }
    )

    model_transport_max_attempts: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum attempts for retryable model transport failures.",
    )

    model_circuit_breaker_enabled: bool = Field(
        default=True,
        description="Enable process-local model circuits and first-packet probing.",
    )

    model_circuit_failure_threshold: int = Field(default=5, ge=1)

    model_circuit_failure_window_seconds: float = Field(default=300, gt=0)

    model_circuit_open_cooldown_seconds: float = Field(default=60, gt=0)

    model_circuit_max_cooldown_seconds: float = Field(default=600, gt=0)

    model_circuit_slow_ratio_threshold: float = Field(
        default=0.5,
        gt=0,
        le=1,
    )

    model_circuit_slow_min_samples: int = Field(default=4, ge=1)

    model_first_packet_probe: Literal["off", "shadow", "enforced"] = "shadow"

    model_first_packet_timeout_seconds: float = Field(default=15, gt=0)

    model_slow_first_packet_threshold_seconds: float = Field(default=8, gt=0)

    context_recovery_max_attempts: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum reactive context recovery attempts per model stage.",
    )

    output_token_escalation_enabled: bool = Field(
        default=True,
        description=(
            "Allow one bounded max-output-token escalation before continuation."
        ),
    )

    output_continuation_max_attempts: int = Field(
        default=3,
        ge=0,
        le=10,
        description="Maximum continuation requests after a truncated response.",
    )

    model_fallbacks: dict[str, list[str]] = Field(
        default_factory=dict,
        description=(
            "Optional frozen model fallback chains keyed by model role. "
            "An empty object disables fallback."
        ),
    )

    model_context_window_overrides: dict[str, int] = Field(
        default_factory=dict,
        description="Explicit context-window overrides keyed by model id.",
    )

    model_max_output_tokens_overrides: dict[str, int] = Field(
        default_factory=dict,
        description="Explicit maximum output-token overrides keyed by model id.",
    )

    unknown_model_context_window_tokens: int = Field(
        default=32_768,
        ge=4_096,
        description=(
            "Conservative context window used when a model has no known profile."
        ),
    )

    model_call_timeout_seconds: float = Field(default=180, gt=0)

    model_backend: Literal["legacy", "litellm"] = Field(
        default="legacy",
        description=(
            "Frozen model access backend. Deployments set MODEL_BACKEND=litellm for "
            "new runs; legacy is retained only for recovery of existing manifests."
        ),
    )

    litellm_policy_revision: str = Field(
        default="v1",
        description="Immutable Git-managed LiteLLM routing policy revision.",
    )

    model_catalog_snapshot: Dict[str, Dict[str, Any]] = Field(
        default_factory=dict,
        description="Frozen /model/info capability and limit projection for this Run.",
    )

    summarization_model: str = Field(
        default="openai:gpt-4.1-mini",
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "openai:gpt-4.1-mini",
                "description": "Model for summarizing research results from Tavily search results"
            }
        }
    )

    summarization_model_max_tokens: int = Field(
        default=8192,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 8192,
                "description": "Maximum output tokens for summarization model"
            }
        }
    )

    research_model: str = Field(
        default="openai:gpt-4.1",
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "openai:gpt-4.1",
                "description": "Model for conducting research. NOTE: Make sure your Researcher Model supports the selected search API."
            }
        }
    )

    supervisor_model: Optional[str] = Field(
        default=None,
        description="LiteLLM supervisor model group; defaults to research_model.",
    )

    research_model_max_tokens: int = Field(
        default=10000,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 10000,
                "description": "Maximum output tokens for research model"
            }
        }
    )

    compression_model: str = Field(
        default="openai:gpt-4.1",
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "openai:gpt-4.1",
                "description": "Model for compressing research findings from sub-agents. NOTE: Make sure your Compression Model supports the selected search API."
            }
        }
    )

    compression_model_max_tokens: int = Field(
        default=8192,
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 8192,
                "description": "Maximum output tokens for compression model"
            }
        }
    )

    final_report_model: str = Field(
        default="openai:gpt-4.1",
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "openai:gpt-4.1",
                "description": "Model for writing the final report from all research findings"
            }
        }
    )

    final_report_model_max_tokens: int = Field(
        default=10000,
        metadata={
            "x-oap-ui-config": {
                "type": "number",
                "default": 10000,
                "description": "Maximum output tokens for final report model"
            }
        }
    )

    @field_validator(
        "model_fallbacks",
        "model_context_window_overrides",
        "model_max_output_tokens_overrides",
        mode="before",
    )
    @classmethod
    def parse_model_recovery_maps(cls, value: Any) -> dict[str, Any]:
        """Accept JSON objects for model recovery configuration."""
        if value is None or value == "":
            return {}
        if isinstance(value, str):
            value = json.loads(value)
        if not isinstance(value, dict):
            raise ValueError("model recovery configuration must be an object")
        return value

    @field_validator("model_fallbacks")
    @classmethod
    def validate_model_fallbacks(
        cls,
        value: dict[str, list[str]],
    ) -> dict[str, list[str]]:
        """Reject unknown roles and empty model identifiers."""
        allowed_roles = {
            "supervisor",
            "researcher",
            "summarization",
            "compression",
            "final_report",
            "report_review",
            "report_reviewer",
            "report_revisor",
            "message_summary",
            "quality_evaluation",
            "egress_classifier",
        }
        unknown = set(value) - allowed_roles
        if unknown:
            raise ValueError(
                "unknown model fallback roles: " + ",".join(sorted(unknown))
            )
        normalized: dict[str, list[str]] = {}
        for role, candidates in value.items():
            if not isinstance(candidates, list):
                raise ValueError(
                    f"model fallback chain for {role} must be an array"
                )
            normalized[role] = [
                str(candidate).strip()
                for candidate in candidates
                if str(candidate).strip()
            ]
        return normalized

    @field_validator(
        "model_context_window_overrides",
        "model_max_output_tokens_overrides",
    )
    @classmethod
    def validate_model_token_overrides(
        cls,
        value: dict[str, int],
    ) -> dict[str, int]:
        """Require positive model capability overrides."""
        normalized = {
            str(model): int(tokens) for model, tokens in value.items()
        }
        if any(tokens < 1 for tokens in normalized.values()):
            raise ValueError("model token overrides must be positive")
        return normalized

    @model_validator(mode="after")
    def validate_model_circuit_thresholds(self) -> "Configuration":
        """Ensure circuit cooldown and TTFT thresholds form valid ranges."""
        if self.supervisor_model is None:
            self.supervisor_model = self.research_model
        if (
            self.model_circuit_max_cooldown_seconds
            < self.model_circuit_open_cooldown_seconds
        ):
            raise ValueError(
                "model_circuit_max_cooldown_seconds must be greater than or "
                "equal to model_circuit_open_cooldown_seconds"
            )
        if (
            self.model_first_packet_timeout_seconds
            <= self.model_slow_first_packet_threshold_seconds
        ):
            raise ValueError(
                "model_first_packet_timeout_seconds must be greater than "
                "model_slow_first_packet_threshold_seconds"
            )
        return self
