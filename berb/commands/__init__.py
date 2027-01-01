"""Claude Scholar enhancement commands for Berb CLI.

This module provides 4 commands for enhanced research workflow:
1. analyze-results - Experiment analysis + report
2. rebuttal-enhanced - Generate rebuttal with AI-checking
3. anti-ai-editing - Remove AI phrasing
4. obsidian-init - Bootstrap Obsidian knowledge base

Author: Georgios-Chrysovalantis Chatzivantsidis
"""

from berb.commands.claude_scholar import (
    cmd_analyze_results,
    cmd_anti_ai_editing,
    cmd_obsidian_init,
    cmd_rebuttal_enhanced,
    setup_claude_scholar_commands,
)
from berb.commands.external_runners import (
    cmd_run_orchestrator,
    cmd_run_reasoner,
)

__all__ = [
    # Command handlers
    "cmd_analyze_results",
    "cmd_rebuttal_enhanced",
    "cmd_anti_ai_editing",
    "cmd_obsidian_init",
    "cmd_run_reasoner",
    "cmd_run_orchestrator",
    # Setup function
    "setup_claude_scholar_commands",
]
