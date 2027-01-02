"""FigureAgent — multi-agent intelligent chart generation system.

Architecture
------------
1. **Planner** — analyzes experiment results and determines which charts
   to generate, their types, layouts, and captions.
2. **CodeGen** — writes the plotting scripts on top of ``figure_kit``, which owns
   the look, and under the design rules in ``style_config``.
3. **Renderer** — executes the scripts. Each figure is measured while it is saved
   and leaves a PNG, a PDF for the paper and the list of faults found.
4. **Critic** — numbers against the results, the measured faults, and a model that
   looks at the image. What can be drawn better goes back to CodeGen.
5. **Integrator** — determines figure placement in the paper and
   generates markdown references with captions.

The ``FigureOrchestrator`` coordinates all agents and produces a
``FigurePlan`` consumed by downstream pipeline stages (paper draft,
paper export).
"""

from berb.agents.figure_agent.orchestrator import (
    FigureOrchestrator,
    FigurePlan,
)

__all__ = ["FigureOrchestrator", "FigurePlan"]
