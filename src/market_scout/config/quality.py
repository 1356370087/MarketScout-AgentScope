"""Runtime quality gates and final report output/review configuration."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from market_scout.quality.policy import QualityEvaluationRigor


class QualityConfigurationMixin(BaseModel):
    """Research quality evaluation rigor, thresholds, and report generation/review fields."""

    final_report_stream_enabled: bool = Field(
        default=False,
        description=(
            "Stream free-text final-report writing through the gateway with "
            "first-packet and idle timeouts instead of one whole-call timeout. "
            "Execution detail only: it never enters the frozen Run contract."
        ),
    )

    report_section_concurrency: int = Field(
        default=2, ge=1, le=6,
        description="Maximum concurrent section or framing calls per report.",
    )

    report_type: str = Field(
        default="default",
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "default",
                "description": "Report product form / genre. Unknown values fall back to 'default'.",
                "options": [
                    {"label": "Default (comprehensive report)", "value": "default"},
                    {"label": "Executive Summary", "value": "executive_summary"},
                    {"label": "Decision Brief", "value": "decision_brief"},
                    {"label": "FAQ", "value": "faq"},
                    {"label": "Comparison Matrix (sectioned)", "value": "comparison_matrix"},
                    {"label": "Pros & Cons (sectioned)", "value": "pros_cons"},
                    {"label": "Literature Review (sectioned)", "value": "literature_review"},
                ],
            }
        },
    )

    output_format: Optional[str] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": None,
                "description": "Output format for the report deliverable. When unset, inherits the report type's default. Unknown values fall back to that profile default.",
                "options": [
                    {"label": "Markdown", "value": "markdown"},
                    {"label": "Structured JSON", "value": "structured_json"},
                    {"label": "Slides", "value": "slides"},
                    {"label": "One-pager", "value": "one_pager"},
                    {"label": "PDF", "value": "pdf"},
                    {"label": "Word (DOCX)", "value": "docx"},
                    {"label": "PowerPoint (PPTX)", "value": "pptx"},
                ],
            }
        },
    )

    reference_style: Optional[str] = Field(
        default=None,
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": None,
                "description": "Citation/reference rendering style. When unset, inherits the report type's default.",
                "options": [
                    {"label": "Numbered ([1] Title: URL)", "value": "numbered"},
                    {"label": "BibTeX-like (@misc{...})", "value": "bibtex_like"},
                ],
            }
        },
    )

    quality_evaluation_enabled: bool = Field(
        default=True,
        description="Evaluate researcher tool results and subagent handoffs at runtime.",
    )

    quality_evaluation_model: str = Field(
        default="openai:qwen3.7-plus",
        description=(
            "Quality-gate model identifier. LiteLLM deployments override this "
            "with a versioned model group."
        ),
    )

    quality_evaluation_model_max_tokens: int = Field(
        default=8192, ge=256,
        description="质量评估单次结构化输出的 Token 上限；默认 8192，为逐项覆盖、证据绑定及前置条件核验保留空间。",
    )

    quality_evaluation_temperature: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=2.0,
        description=(
            "Optional sampling temperature for the runtime quality evaluator. "
            "Unset keeps the provider default; low values such as 0.1 reduce "
            "evaluation randomness and stabilize gate verdicts."
        ),
    )

    quality_evaluation_base_url: Optional[str] = Field(
        default=None,
        description=(
            "Optional provider endpoint override. DashScope Qwen falls back to its "
            "public OpenAI-compatible endpoint when this is unset."
        ),
    )

    quality_evaluation_fail_open: bool = Field(
        default=False,
        description=(
            "Continue on evaluator transport or parsing failures; deterministic "
            "evidence admission checks still apply."
        ),
    )

    quality_evaluation_rigor: QualityEvaluationRigor = Field(
        default=QualityEvaluationRigor.BALANCED,
        description=(
            "Semantic approval rigor for runtime and offline quality Judges. "
            "Safety, execution compliance, and evidence integrity remain hard gates."
        ),
        metadata={
            "x_oap_ui_config": {
                "type": "select",
                "default": "balanced",
                "options": [
                    {"label": "极宽松", "value": "very_relaxed"},
                    {"label": "宽松", "value": "relaxed"},
                    {"label": "均衡", "value": "balanced"},
                    {"label": "严格", "value": "strict"},
                    {"label": "极严格", "value": "very_strict"},
                ],
                "description": "质量审批严格程度；默认使用均衡模式。",
            }
        },
    )

    quality_evaluation_min_sources: int = Field(default=2, ge=0, le=20)

    quality_evaluation_max_input_chars: int = Field(
        default=30000,
        ge=1000,
        description=(
            "Hard character limit for the complete serialized JSON payload sent "
            "to a runtime quality evaluator. Oversized semantic fields are "
            "truncated with an explicit input_truncated marker."
        ),
    )

    report_review_enabled: bool = Field(
        default=True,
        description="Review and, when needed, revise the final report draft before publication.",
        metadata={
            "x_oap_ui_config": {
                "type": "boolean",
                "default": False,
                "description": "启用最终报告成品 Reviewer → Revisor 闭环。",
            }
        },
    )

    report_review_model: Optional[str] = Field(
        default=None,
        description=(
            "Model spec (provider:model) for final report review. When unset, "
            "quality_evaluation_model is used."
        ),
        metadata={
            "x_oap_ui_config": {
                "type": "text",
                "default": "",
                "description": "最终报告 Reviewer 模型；留空时复用质量评估模型。",
            }
        },
    )

    report_review_model_max_tokens: int = Field(
        default=8192,
        ge=256,
        description="Maximum structured output tokens for one final report review.",
        metadata={
            "x_oap_ui_config": {
                "type": "number",
                "default": 8192,
                "min": 256,
                "description": "最终报告 Reviewer 单次结构化输出 Token 上限。",
            }
        },
    )

    report_review_temperature: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=2.0,
        description="Optional sampling temperature for the final report reviewer.",
    )

    report_review_max_input_chars: int = Field(
        default=40000,
        ge=1000,
        description="Hard character limit for the report reviewer input projection.",
    )

    report_review_max_revisions: int = Field(
        default=1,
        ge=0,
        le=3,
        description="Maximum bounded Revisor passes after the initial report review.",
    )

    report_review_fail_open: bool = Field(
        default=False,
        description=(
            "Publish a clearly marked degraded draft when the report reviewer "
            "is unavailable; deterministic safety checks still fail closed."
        ),
    )

    quality_risk_mode: Literal["auto", "high", "standard"] = Field(
        default="auto",
        description=(
            "Classify caveat-admission risk automatically from versioned "
            "medical/legal/finance rules, or force high/standard behavior."
        ),
    )

    quality_caveat_admission_enabled: bool = Field(
        default=True,
        description=(
            "Allow coverage-complete, non-high-risk handoffs with only soft "
            "uncertainties to enter report synthesis."
        ),
    )

    quality_gap_recovery_max_attempts: int = Field(
        default=1,
        ge=0,
        le=3,
        description=(
            "Additional bounded Researcher turns reserved for explicit "
            "quality-assessment gaps after the normal tool-call limit."
        ),
    )
