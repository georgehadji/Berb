"""Single Source of Truth (SSOT) for per-task model selection.

Owns three things and nothing else:

* which model runs a given pipeline task, and its fallback chain
* the sampling temperature that task should use
* which models refuse a temperature at all

Price/context/capability metadata stays in ``openrouter_models_data.py``;
this module never duplicates it. Every id here is asserted to exist in that
catalogue by ``tests/test_model_registry.py``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from berb.config import RCConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaskProfile:
    """Model chain and sampling policy for one pipeline task."""

    primary: str
    fallbacks: tuple[str, ...] = ()
    temperature: float = 0.7
    # OpenRouter reasoning effort; "" leaves the model's own default.
    effort: str = ""
    # Another task whose models this one must not use, so that none checks its own work.
    independent_of: str = ""

    @property
    def chain(self) -> tuple[str, ...]:
        return (self.primary, *self.fallbacks)


# Temperature rationale, per task:
#   deterministic work (labels, code, extraction) -> near 0, because a
#   resampled answer that differs is a bug, not variety.
#   generative prose -> 0.7, the usual quality/diversity knee.
#   review -> 0.6: the ensemble wants *disagreeing* reviewers, so some
#   spread is the point; lower would collapse the personas together.
#
# Model rationale (2026-12-28; scores, live tests and prices are in
# tasks/model_selection_2026-12.md):
#   review runs on a different vendor from writing, so no model grades its
#   own prose, and on one that rarely invents facts.
#   code_review shares no model with code, fallbacks included, for the same reason.
#   fast needs fallbacks that accept effort "none"; some models reject it.
TASK_PROFILES: dict[str, TaskProfile] = {
    "fast": TaskProfile(
        primary="deepseek/deepseek-v4.1-flash-1214",
        fallbacks=("openai/gpt-6.1-terra", "google/gemini-2.5-flash-lite"),
        temperature=0.0,
        effort="none",
    ),
    "literature": TaskProfile(
        primary="deepseek/deepseek-v4.1-flash-1214",
        fallbacks=("moonshotai/kimi-k3.2-flash", "openai/gpt-6.1-terra"),
        temperature=0.2,
        effort="low",
    ),
    "reasoning": TaskProfile(
        primary="anthropic/claude-opus-5.6",
        fallbacks=("openai/gpt-6.2-sol", "google/gemini-4-neon"),
        temperature=0.3,
        effort="high",
    ),
    "code": TaskProfile(
        primary="openai/gpt-6.2-sol",
        fallbacks=("anthropic/claude-sonnet-5.6", "deepseek/deepseek-v4.1-flash-1214"),
        temperature=0.1,
        effort="high",
    ),
    "writing": TaskProfile(
        primary="anthropic/claude-sonnet-5.6",
        fallbacks=("google/gemini-4-neon", "openai/gpt-6.2-sol"),
        temperature=0.7,
        effort="medium",
    ),
    "review": TaskProfile(
        primary="google/gemini-4-neon",
        fallbacks=("openai/gpt-6.2-sol", "anthropic/claude-opus-5.6"),
        temperature=0.6,
        effort="medium",
    ),
    # The critics of a finished paper, each on another vendor than "review". Without fallbacks: a second
    # seat that quietly runs on the first one's model is no second opinion.
    "review_second": TaskProfile(
        primary="openai/gpt-6.2-sol",
        fallbacks=(),
        temperature=0.6,
        effort="medium",
    ),
    "review_third": TaskProfile(
        primary="anthropic/claude-opus-5.6",
        fallbacks=(),
        temperature=0.6,
        effort="medium",
    ),
    "code_review": TaskProfile(
        primary="anthropic/claude-opus-5.6",
        fallbacks=("google/gemini-4-neon", "moonshotai/kimi-k3.2-flash"),
        temperature=0.1,
        effort="high",
        independent_of="code",
    ),
    "vision": TaskProfile(
        primary="moonshotai/kimi-k3.2-flash",
        fallbacks=("deepseek/deepseek-v4.1-flash-1214", "openai/gpt-6.1-terra"),
        temperature=0.2,
        effort="low",
    ),
    "image_gen": TaskProfile(
        primary="google/gemini-nano-banana-3",
        fallbacks=("google/gemini-nano-banana-2.1", "google/gemini-3.1-flash-image"),
        temperature=1.0,
    ),
}

# Cross-encoder that orders search results before screening (llm/rerank.py).
RERANK_MODEL = "cohere/rerank-5-fast"

# Answers yes/no questions with probabilities (llm/decisions.py).
DECISION_MODEL = "typesafe/jev-1.16"

# Base model that invents abstracts as raw ideas for topics (trends/topic_drafts.py). Not a
# task: it only continues text, and tasks fall back to chat models.
DRAFT_MODEL = "river/river-1-base"

# Which task each pipeline stage is. Keys are pipeline Stage values; importing
# the enum here would be circular, so tests/test_model_registry.py checks them.
STAGE_TASKS: dict[int, str] = {
    1: "reasoning",  # TOPIC_INIT
    2: "reasoning",  # PROBLEM_DECOMPOSE
    3: "fast",  # SEARCH_STRATEGY
    4: "fast",  # LITERATURE_COLLECT
    5: "literature",  # LITERATURE_SCREEN
    6: "fast",  # KNOWLEDGE_EXTRACT
    7: "reasoning",  # SYNTHESIS
    8: "reasoning",  # HYPOTHESIS_GEN
    9: "reasoning",  # EXPERIMENT_DESIGN
    10: "code",  # CODE_GENERATION
    11: "fast",  # RESOURCE_PLANNING
    12: "code",  # EXPERIMENT_RUN
    13: "code",  # ITERATIVE_REFINE
    14: "code",  # RESULT_ANALYSIS: mostly figure scripts and numbers
    15: "reasoning",  # RESEARCH_DECISION
    16: "writing",  # PAPER_OUTLINE
    17: "writing",  # PAPER_DRAFT
    18: "review",  # PEER_REVIEW
    19: "writing",  # PAPER_REVISION
    20: "review",  # QUALITY_GATE
    21: "fast",  # KNOWLEDGE_ARCHIVE
    22: "writing",  # EXPORT_PUBLISH
    23: "literature",  # CITATION_VERIFY
}

# Reasoning-family models pin sampling internally and reject an explicit
# temperature (the API errors rather than clamping). This is a property of
# the reasoning family, NOT of the vendor: openai/gpt-4o accepts temperature
# normally. Matched by pattern so newly-added o-series and reasoning
# variants are covered without editing this list.
# The ``openai/`` prefix is optional throughout: OpenRouter uses the slug
# form, while a direct OpenAI base_url takes the bare id ("o3"). Both reach
# the same model and both must be recognised.
_FIXED_TEMPERATURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:openai/)?o\d"),  # o1, o3, o3-mini, o4-mini, ...
    re.compile(r"^(?:openai/)?gpt-5.*(-pro|-codex)"),  # gpt-5 reasoning variants
    # Claude 4.7 and later answer 400 to any temperature but the default. Bare ids
    # only: OpenRouter drops the parameter for them itself.
    re.compile(r"^claude-(?:fable|mythos|(?:opus|sonnet|haiku)-(?:4[.-][7-9]|[5-9]))(?!\d)"),
)

# Reasoning models also renamed the output-budget field: they take
# ``max_completion_tokens`` and reject ``max_tokens``.
_MAX_COMPLETION_TOKENS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:openai/)?o\d"),
    re.compile(r"^(?:openai/)?gpt-5"),
)


def bare(model_id: str) -> str:
    """Strip the ``provider/`` slug prefix from *model_id*.

    Registry ids are OpenRouter slugs. Callers that talk to a vendor's own
    API (Google GenAI, for one) need the unprefixed id the vendor expects.
    """
    return model_id.split("/", 1)[-1]


def _normalize(model_id: str) -> str:
    return model_id.split(":", 1)[0]  # drop :batch / :free variant suffix


def model_pins_temperature(model_id: str) -> bool:
    """True when *model_id* refuses an explicit temperature parameter.

    Callers must omit the field entirely for these models; sending even the
    model's own effective value is rejected by the API.
    """
    base = _normalize(model_id)
    return any(p.search(base) for p in _FIXED_TEMPERATURE_PATTERNS)


def model_uses_max_completion_tokens(model_id: str) -> bool:
    """True when *model_id* wants ``max_completion_tokens``, not ``max_tokens``."""
    base = _normalize(model_id)
    return any(p.search(base) for p in _MAX_COMPLETION_TOKENS_PATTERNS)


@dataclass(frozen=True)
class ModelsConfig:
    """Per-task overrides from the ``models:`` config block.

    An empty string means "no override" and falls through to TASK_PROFILES.
    """

    fast: str = ""
    literature: str = ""
    reasoning: str = ""
    code: str = ""
    writing: str = ""
    review: str = ""
    review_second: str = ""
    review_third: str = ""
    code_review: str = ""
    vision: str = ""
    image_gen: str = ""
    temperatures: tuple[tuple[str, float], ...] = field(default=())
    # Pick the model per pipeline stage (STAGE_TASKS) instead of running every
    # stage on llm.primary_model. OpenRouter only: the ids are its slugs.
    by_stage: bool = False
    # Score every paper of the novelty check with DECISION_MODEL. OpenRouter only.
    decisions: bool = True

    def override_for(self, task: str) -> str:
        return getattr(self, task, "") if task in TASK_PROFILES else ""

    def temperature_for(self, task: str) -> float | None:
        return dict(self.temperatures).get(task)


def resolve(task: str, cfg: RCConfig | None = None) -> str:
    """Return the model id for *task* (config override wins over the default)."""
    return resolve_chain(task, cfg)[0]


def resolve_chain(task: str, cfg: RCConfig | None = None) -> tuple[str, ...]:
    """Return the full ``(primary, *fallbacks)`` chain for *task*.

    A config override replaces the primary but keeps the curated fallbacks
    behind it, so overriding one model never leaves a task without a safety
    net. A task that is ``independent_of`` another skips every model the other
    may use, overrides included. Unregistered tasks fall back to the global primary/fallback models.
    """
    profile = TASK_PROFILES.get(task)
    models_cfg = getattr(cfg, "models", None)
    override = models_cfg.override_for(task) if models_cfg else ""

    if profile is None:
        llm = getattr(cfg, "llm", None)
        if llm and llm.primary_model:
            return (llm.primary_model, *tuple(llm.fallback_models))
        raise ValueError(
            f"No model registered for task {task!r} and no llm.primary_model configured. "
            f"Known tasks: {', '.join(sorted(TASK_PROFILES))}"
        )

    chain = (override, *profile.chain) if override else profile.chain
    if not profile.independent_of:
        return chain
    taken = set(resolve_chain(profile.independent_of, cfg))
    if override in taken:
        logger.warning(
            "models.%s: %s also does %s; using another model",
            task,
            override,
            profile.independent_of,
        )
    return tuple(model for model in chain if model not in taken)


def routes_by_stage(cfg: RCConfig | None) -> bool:
    """True when each pipeline stage should run on its own task's model."""
    models_cfg = getattr(cfg, "models", None)
    return bool(
        getattr(models_cfg, "by_stage", False)
        and getattr(getattr(cfg, "llm", None), "provider", "") == "openrouter"
    )


def decision_model(cfg: RCConfig | None) -> str:
    """Model that scores papers in the novelty check; empty if that is switched off."""
    wanted = getattr(getattr(cfg, "models", None), "decisions", ModelsConfig.decisions)
    return DECISION_MODEL if wanted else ""


def figure_vision_model(cfg: RCConfig) -> str:
    """Model that looks at rendered figures; empty if none was chosen."""
    chosen = cfg.experiment.figure_agent.vision_model
    return chosen or (resolve("vision", cfg) if routes_by_stage(cfg) else "")


def stage_model(stage: int, cfg: RCConfig) -> str:
    """Model that drives *stage* under *cfg*."""
    if routes_by_stage(cfg) and stage in STAGE_TASKS:
        return resolve(STAGE_TASKS[stage], cfg)
    return cfg.llm.primary_model


def price_sorted_chain(task: str, cfg: RCConfig | None = None) -> tuple[str, ...]:
    """*task*'s chain reordered cheapest-input-price first.

    Prices come from the catalogue, which is their SSOT — this function adds
    no price data of its own. Models the catalogue does not list sort last
    rather than being dropped, so an unknown id never silently disappears
    from a chain.
    """
    from berb.llm.openrouter_models_data import OPENROUTER_MODELS

    def key(model_id: str) -> tuple[int, float]:
        entry = OPENROUTER_MODELS.get(model_id)
        return (1, 0.0) if entry is None else (0, entry.input_price)

    return tuple(sorted(resolve_chain(task, cfg), key=key))


def temperature_for(task: str, model_id: str, cfg: RCConfig | None = None) -> float | None:
    """Sampling temperature for *task*, or None if *model_id* forbids one.

    None means "omit the parameter from the request" — it is not a synonym
    for 0.0, and callers must not substitute a default.
    """
    if model_pins_temperature(model_id):
        return None
    models_cfg = getattr(cfg, "models", None)
    if models_cfg and (override := models_cfg.temperature_for(task)) is not None:
        return override
    profile = TASK_PROFILES.get(task)
    return profile.temperature if profile else 0.7


__all__ = [
    "DECISION_MODEL",
    "RERANK_MODEL",
    "STAGE_TASKS",
    "TASK_PROFILES",
    "ModelsConfig",
    "TaskProfile",
    "bare",
    "decision_model",
    "model_pins_temperature",
    "model_uses_max_completion_tokens",
    "price_sorted_chain",
    "resolve",
    "resolve_chain",
    "routes_by_stage",
    "stage_model",
    "temperature_for",
]
