"""Sandbox control plane, egress approval, and classifier configuration."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from market_scout.platform.runtime import environment as config_environment


class SandboxConfigurationMixin(BaseModel):
    """Sandbox policy, egress approval modes, classifier limits, and legacy rejection validators."""

    egress_classifier_model: Optional[str] = Field(
        default=None,
        description=(
            "Model spec (provider:model) for the sandbox egress approval "
            "classifier. Falls back to quality_evaluation_model when unset."
        ),
    )

    egress_classifier_stages: Literal["both", "fast", "thinking"] = Field(
        default="both",
        description=(
            "Classifier pipeline shape: both stages, fast single-word filter "
            "only, or structured thinking stage only."
        ),
    )

    egress_classifier_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        le=120.0,
        description=(
            "Per-target wall-clock budget for classifier calls; expiry "
            "fails safe to manual approval."
        ),
    )

    egress_classifier_max_calls_per_run: int = Field(
        default=200,
        ge=0,
        le=10_000,
        description=(
            "Model-call budget for the egress classifier per run; exhaustion "
            "fails safe to manual approval."
        ),
    )

    egress_classifier_max_consecutive_failures: int = Field(
        default=5,
        ge=1,
        le=50,
        description=(
            "Consecutive classifier failures before auto mode degrades to "
            "manual approval for the rest of the run."
        ),
    )

    sandbox_enabled: bool = Field(
        default=False,
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "Enable fail-closed sandbox execution for async Researcher tasks."
            }
        }
    )

    sandbox_policy_path: str = Field(
        default="config/sandbox-policy.toml",
        description="Administrator-owned SandboxPolicyBundle TOML path.",
    )

    sandbox_controller_socket: str = Field(
        default="/run/marketscout/sandbox-controller.sock",
        description="Unix socket exposed by the trusted sandbox controller.",
    )

    sandbox_gateway_url: str = Field(
        default="http://sandbox-gateway:8081",
        description="Internal data-plane URL for the sandbox gateway.",
    )

    sandbox_root_signing_key: Optional[str] = Field(
        default=None,
        description="Base64 root key used to derive sandbox capability keys.",
    )

    sandbox_profile_id: str = Field(
        default="research-gateway-only",
        description="Resolved administrator profile pinned into a V7 run.",
    )

    sandbox_policy_digest: str = Field(
        default="disabled",
        description="Canonical policy digest frozen for one run.",
    )

    sandbox_runtime_digest: str = Field(
        default="disabled",
        description="Immutable runtime/profile digest frozen for one run.",
    )

    gateway_protocol_version: int = Field(
        default=2,
        ge=1,
        description="Worker/Gateway wire protocol version.",
    )

    sandbox_egress_approval_mode: Literal["profile", "manual", "auto", "open"] = Field(
        default="profile",
        description=(
            "Run egress approval mode within the administrator baseline: "
            "profile follows the TOML unknown_target; manual asks per unknown "
            "domain; auto engages the egress classifier; open admits unknown "
            "domains. Wider-than-baseline settings fail closed to the baseline."
        ),
    )

    sandbox_egress_pending_wait_seconds: float = Field(
        default=240.0,
        gt=0,
        description=(
            "Maximum blocking window for a gateway egress call attaching to a "
            "pending human approval before it returns approval_required."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_sandbox_fields(cls, value: Any) -> Any:
        """Reject removed V6 sandbox fields instead of silently ignoring them."""
        if not isinstance(value, dict):
            return value
        legacy_fields = {
            "enable_docker_sandbox",
            "sandbox_provider",
            "sandbox_image",
            "sandbox_workspace_root",
            "sandbox_network_mode",
            "sandbox_allowed_domains",
            "sandbox_cleanup_policy",
            "sandbox_timeout_seconds",
            "sandbox_memory",
            "sandbox_cpus",
            "sandbox_pids_limit",
            "sandbox_read_only_rootfs",
            "sandbox_user",
        }
        found = sorted(legacy_fields.intersection(value))
        if found:
            raise ValueError(
                "legacy_sandbox_config_removed:"
                + ",".join(found)
                + ";see=docs/07-Docker沙箱隔离修复SPEC.md"
            )
        return value

    @model_validator(mode="after")
    def validate_sandbox_v7(self) -> "Configuration":
        """Fail closed when V7 sandbox execution lacks hard prerequisites."""
        if not self.sandbox_enabled:
            return self
        # Native synchronous and team researchers both use governed Gateway
        # ports. ProductionRunFactory verifies those ports and SQL accounting;
        # scheduling mode is independent of the sandbox security boundary.
        from market_scout.sandbox.crypto import decode_root_key
        from market_scout.sandbox.schema import load_policy_bundle

        scoped_present = any(
            (config_environment.get(name) or "").strip()
            for name in (
                "SANDBOX_GATEWAY_SERVICE_KEY",
                "SANDBOX_CONTROLLER_SERVICE_KEY",
                "SANDBOX_WORKER_TOKEN_AUTH_KEY",
                "SANDBOX_TASK_TOKEN_PRIVATE_KEY",
                "SANDBOX_TASK_TOKEN_PUBLIC_KEY",
            )
        )
        if self.sandbox_root_signing_key:
            decode_root_key(self.sandbox_root_signing_key)
        elif not scoped_present:
            raise ValueError("sandbox_unavailable:root_signing_key")
        load_policy_bundle(self.sandbox_policy_path)
        return self
