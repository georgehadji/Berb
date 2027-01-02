"""Reasoning methods for Berb autonomous research pipeline.

This module provides advanced reasoning methods for enhanced decision-making
throughout the 23-stage research pipeline.

Available Methods:
- Multi-Perspective: 4 perspectives (constructive, destructive, systemic, minimalist)
- Pre-Mortem: checks for an experiment plan (functions, not in the registry)
- Bayesian Reasoning: Probability-based belief updates
- Debate: challenge of a doubtful decision (functions, not in the registry)
- Dialectical: Thesis/Antithesis/Aufhebung synthesis
- Research: Iterative search and synthesis
- Socratic: Question-driven understanding
- Scientific: Hypothesis generation and testing
- Jury: Orchestrated multi-agent evaluation

Usage:
    # Option 1: Direct import (for one-off usage)
    from berb.reasoning import MultiPerspectiveMethod
    method = MultiPerspectiveMethod(router)
    result = await method.execute(context)

    # Option 2: Registry singleton (recommended for reuse)
    from berb.reasoning.registry import get_reasoner, create_reasoner, list_reasoners

    # Get singleton instance (same instance returned on subsequent calls)
    method = get_reasoner("multi_perspective", router)
    result = await method.execute(context)

    # Create new instance (always fresh)
    method = create_reasoner("jury", llm_client, jury_size=5)
    result = await method.execute(context)

    # List available methods
    print(list_reasoners())  # ['multi_perspective', ...]

# Author: Georgios-Chrysovalantis Chatzivantsidis
"""

from berb.reasoning.base import (
    MethodType,
    ReasoningContext,
    ReasoningMethod,
    ReasoningResult,
    create_context,
)
from berb.reasoning.bayesian import (
    BayesianMethod,
    BayesianResult,
    Evidence,
    Hypothesis,
)
from berb.reasoning.debate import (
    Challenge,
    Doubt,
    challenge,
    find_doubt,
)
from berb.reasoning.dialectical import (
    DialecticalMethod,
    DialecticalPosition,
    DialecticalResult,
)
from berb.reasoning.jury import (
    Juror,
    JurorRole,
    JuryMethod,
    JuryResult,
)
from berb.reasoning.multi_perspective import (
    MultiPerspectiveMethod,
    PerspectiveCandidate,
    PerspectiveScore,
    PerspectiveType,
)
from berb.reasoning.pre_mortem import (
    find_risks,
    revise_plan,
)
from berb.reasoning.registry import (
    ReasonerRegistry,
    create_reasoner,
    get_reasoner,
    list_reasoners,
)
from berb.reasoning.research import (
    ResearchIteration,
    ResearchMethod,
    ResearchResult,
)
from berb.reasoning.scientific import (
    ExperimentDesign,
    ScientificMethod,
    ScientificResult,
)
from berb.reasoning.scientific import (
    Hypothesis as ScientificHypothesis,
)
from berb.reasoning.socratic import (
    FalsificationCritic,
    SocraticMethod,
    SocraticQuestion,
    SocraticResult,
)

__all__ = [
    # Base classes
    "ReasoningMethod",
    "ReasoningResult",
    "ReasoningContext",
    "MethodType",
    "create_context",
    # Registry (recommended usage)
    "ReasonerRegistry",
    "get_reasoner",
    "create_reasoner",
    "list_reasoners",
    # Multi-Perspective
    "MultiPerspectiveMethod",
    "PerspectiveType",
    "PerspectiveCandidate",
    "PerspectiveScore",
    # Pre-Mortem
    "find_risks",
    "revise_plan",
    # Bayesian
    "BayesianMethod",
    "Hypothesis",
    "Evidence",
    "BayesianResult",
    # Debate
    "Challenge",
    "Doubt",
    "challenge",
    "find_doubt",
    # Dialectical
    "DialecticalMethod",
    "DialecticalPosition",
    "DialecticalResult",
    # Research
    "ResearchMethod",
    "ResearchIteration",
    "ResearchResult",
    # Socratic
    "SocraticMethod",
    "FalsificationCritic",
    "SocraticQuestion",
    "SocraticResult",
    # Scientific
    "ScientificMethod",
    "ScientificHypothesis",
    "ExperimentDesign",
    "ScientificResult",
    # Jury
    "JuryMethod",
    "Juror",
    "JurorRole",
    "JuryResult",
]
