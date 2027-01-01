"""Claude Scholar enhancement commands for Berb CLI.

Provides 4 commands:
1. analyze-results - Experiment analysis + report
2. rebuttal-enhanced - Generate rebuttal from reviews
3. anti-ai-editing - Remove AI phrasing
4. obsidian-init - Bootstrap Obsidian knowledge base

Author: Georgios-Chrysovalantis Chatzivantsidis

Usage:
    berb analyze-results --data results.csv --output report.md
    berb rebuttal-enhanced --manuscript paper.pdf --reviews reviews.txt
    berb anti-ai-editing --input draft.md --output revised.md
    berb obsidian-init --vault ~/Vault/
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


# =============================================================================
# Command: analyze-results
# =============================================================================


def cmd_analyze_results(args: argparse.Namespace) -> int:
    """Analyze experiment results and generate report."""
    from berb.agents.specialized import AgentConfig, ExperimentAnalystAgent

    print("Analyzing experiment results...")

    # Load data files
    data_files = [Path(f) for f in args.data]
    for df in data_files:
        if not df.exists():
            print(f"Error: Data file not found: {df}")
            return 1

    # Create agent
    config = AgentConfig(
        llm_client=None,  # Will use default
        verbose=args.verbose,
    )
    ExperimentAnalystAgent(config)

    try:
        # Load data
        import pandas as pd

        dataframes = []
        for df_path in data_files:
            if df_path.suffix == ".csv":
                df = pd.read_csv(df_path)
            elif df_path.suffix in (".xlsx", ".xls"):
                df = pd.read_excel(df_path)
            else:
                print(f"Warning: Unsupported format: {df_path}")
                continue

            dataframes.append(df)

        if not dataframes:
            print("No valid data files loaded")
            return 1

        print(f"Loaded {len(dataframes)} data files")

        # Generate analysis
        # Note: This would normally call the agent, but we'll create a simple report
        report = "# Experiment Analysis Report\n\n"
        report += "## Data Summary\n\n"
        report += f"Analyzed {len(dataframes)} data files:\n\n"

        for i, df in enumerate(dataframes, 1):
            report += f"### Dataset {i}\n"
            report += f"- Shape: {df.shape[0]} rows × {df.shape[1]} columns\n"
            report += f"- Columns: {', '.join(df.columns[:10])}"
            if len(df.columns) > 10:
                report += f" ... and {len(df.columns) - 10} more"
            report += "\n\n"

        # Write report
        if args.output:
            output_file = Path(args.output)
            output_file.parent.mkdir(parents=True, exist_ok=True)
            output_file.write_text(report, encoding="utf-8")
            print(f"Report written to: {output_file}")
        else:
            print(report)

        return 0

    except Exception as e:
        print(f"Error: {e}")
        return 1


# =============================================================================
# Command: rebuttal (already exists in CLI, but enhanced version here)
# =============================================================================


def cmd_rebuttal_enhanced(args: argparse.Namespace) -> int:
    """Generate enhanced rebuttal letter."""
    from berb.writing.anti_ai import AntiAIEncoder
    from berb.writing.rebuttal_generator import RebuttalGenerator

    print("Generating rebuttal letter...")

    manuscript = Path(args.manuscript)
    reviews_file = Path(args.reviews)

    if not manuscript.exists():
        print(f"Error: Manuscript not found: {manuscript}")
        return 1

    if not reviews_file.exists():
        print(f"Error: Reviews file not found: {reviews_file}")
        return 1

    try:
        # Read reviews
        reviews_text = reviews_file.read_text(encoding="utf-8")

        # Parse reviews (simple format: one review per section)
        reviews = []
        current_review = {"reviewer": "Unknown", "comments": []}

        for line in reviews_text.split("\n"):
            line = line.strip()
            if not line:
                continue

            if line.startswith("Reviewer"):
                if current_review["comments"]:
                    reviews.append(current_review)
                current_review = {"reviewer": line, "comments": []}
            elif line.startswith("-"):
                current_review["comments"].append(line[1:].strip())

        if current_review["comments"]:
            reviews.append(current_review)

        print(f"Parsed {len(reviews)} reviewer comments")

        # Generate rebuttal
        RebuttalGenerator()

        # Simple rebuttal generation (would use LLM in full implementation)
        rebuttal = "# Rebuttal Letter\n\n"
        rebuttal += "Dear Area Chair and Reviewers,\n\n"
        rebuttal += "We thank the reviewers for their constructive feedback on our manuscript. "
        rebuttal += "Below we provide point-by-point responses to all comments.\n\n"
        rebuttal += "---\n\n"

        for review in reviews:
            rebuttal += f"## {review['reviewer']}\n\n"

            for i, comment in enumerate(review["comments"], 1):
                rebuttal += f"**Comment {i}:** {comment}\n\n"
                rebuttal += "**Response:** We appreciate this comment. "
                rebuttal += "[Detailed response would be generated by LLM]\n\n"

            rebuttal += "---\n\n"

        # Anti-AI editing
        if args.no_ai_check:
            encoder = AntiAIEncoder()
            import asyncio

            result = asyncio.run(encoder.analyze(rebuttal))

            if result.phrases:
                print(f"\nFound {len(result.phrases)} AI-like phrases to revise")
                rebuttal = result.revised_text

        # Write rebuttal
        output = Path(args.output) if args.output else Path("rebuttal.md")
        output.write_text(rebuttal, encoding="utf-8")
        print(f"Rebuttal letter written to: {output}")

        return 0

    except Exception as e:
        print(f"Error: {e}")
        return 1


# =============================================================================
# Command: anti-ai-editing
# =============================================================================


def cmd_anti_ai_editing(args: argparse.Namespace) -> int:
    """Remove AI phrasing from text."""
    from berb.writing.anti_ai import AntiAIEncoder

    print(f"Editing {args.input} for AI-like phrasing...")

    input_file = Path(args.input)
    if not input_file.exists():
        print(f"Error: Input file not found: {input_file}")
        return 1

    try:
        # Read text
        text = input_file.read_text(encoding="utf-8")

        # Analyze and edit
        encoder = AntiAIEncoder(
            sensitivity=args.sensitivity,
            auto_replace=True,
        )

        import asyncio

        result = asyncio.run(encoder.analyze(text))

        print(f"Found {len(result.phrases)} AI-like phrases")
        print(f"AI score: {result.ai_score:.2f}")

        if result.suggestions:
            print("\nSuggestions:")
            for sug in result.suggestions:
                print(f"  - {sug}")

        # Write revised text
        # The edit puts placeholders in the text, so never default to the original.
        output_file = (
            Path(args.output) if args.output else input_file.with_stem(f"{input_file.stem}.revised")
        )
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(result.revised_text, encoding="utf-8")

        print(f"\nRevised text written to: {output_file}")

        return 0

    except Exception as e:
        print(f"Error: {e}")
        return 1


# =============================================================================
# Command: obsidian-init
# =============================================================================


def cmd_obsidian_init(args: argparse.Namespace) -> int:
    """Bootstrap Obsidian knowledge base."""

    vault_path = Path(args.vault).expanduser()

    print(f"Initializing Obsidian vault at: {vault_path}")

    if not vault_path.exists():
        print(f"Error: Vault directory not found: {vault_path}")
        print("Please create the directory first or check the path")
        return 1

    try:
        # Create Berb-specific folders
        folders = [
            "Knowledge",
            "Literature",
            "Writing",
            "Results",
            "Papers",
            "Templates",
        ]

        for folder in folders:
            (vault_path / folder).mkdir(exist_ok=True)
            print(f"  Created: {folder}/")

        # Create templates
        templates_dir = vault_path / "Templates"

        # Knowledge card template
        kc_template = """---
created: {{date}}
type: knowledge-card
tags: []
source: ""
---

# {{title}}

## Summary

<!-- One-paragraph summary -->

## Key Concepts

<!-- Bullet points of key concepts -->

## Related

<!-- Links to related notes -->

## References

<!-- Bibliographic references -->
"""

        (templates_dir / "Knowledge Card.md").write_text(kc_template, encoding="utf-8")

        # Literature note template
        lit_template = """---
created: {{date}}
type: literature-note
tags: []
doi: ""
zotero_link: ""
---

# {{title}}

## Citation

<!-- Full citation -->

## Summary

<!-- Paper summary -->

## Key Contributions

<!-- Bullet points -->

## Methods

<!-- Methodology description -->

## Results

<!-- Key results -->

## Notes

<!-- Your notes and critique -->

## Related

<!-- Links to related papers -->
"""

        (templates_dir / "Literature Note.md").write_text(lit_template, encoding="utf-8")

        # Experiment report template
        exp_template = """---
created: {{date}}
type: experiment-report
tags: []
experiment_id: ""
---

# {{title}}

## Hypothesis

<!-- What was tested -->

## Methods

<!-- Experimental setup -->

## Results

<!-- Results with figures -->

## Analysis

<!-- Statistical analysis -->

## Conclusion

<!-- What we learned -->

## Next Steps

<!-- Follow-up experiments -->
"""

        (templates_dir / "Experiment Report.md").write_text(exp_template, encoding="utf-8")

        print("\nCreated templates:")
        print("  - Knowledge Card.md")
        print("  - Literature Note.md")
        print("  - Experiment Report.md")

        # Create config file
        config_content = f"""# Berb-Obsidian Configuration

vault_path: "{vault_path}"
auto_export: true
knowledge_base:
  obsidian:
    enabled: true
    vault_path: "{vault_path}"
    auto_export: true
"""

        config_file = vault_path / "berb-config.yaml"
        config_file.write_text(config_content, encoding="utf-8")

        print(f"\nConfiguration file created: {config_file}")
        print("\nObsidian vault initialized successfully!")
        print("\nNext steps:")
        print("  1. Open vault in Obsidian")
        print("  2. Install recommended plugins:")
        print("     - Dataview")
        print("     - Templater")
        print("     - QuickAdd")
        print("  3. Run: berb run --topic 'Your topic'")

        return 0

    except Exception as e:
        print(f"Error: {e}")
        return 1


# =============================================================================
# Command registration helpers
# =============================================================================


def setup_claude_scholar_commands(parser: argparse._SubParsersAction) -> None:
    """
    Setup Claude Scholar enhancement commands.

    Args:
        parser: ArgumentParser subparsers
    """
    # Analyze results
    cmd = parser.add_parser(
        "analyze-results",
        help="Analyze experiment results and generate report",
    )
    cmd.add_argument("--data", nargs="+", required=True, help="Data files")
    cmd.add_argument("--output", "-o", help="Output report file")
    cmd.add_argument("--verbose", action="store_true", help="Verbose output")

    # Rebuttal (enhanced)
    cmd = parser.add_parser(
        "rebuttal-enhanced",
        help="Generate enhanced rebuttal letter with AI-checking",
    )
    cmd.add_argument("--manuscript", required=True, help="Manuscript PDF")
    cmd.add_argument("--reviews", required=True, help="Reviewer comments file")
    cmd.add_argument("--output", "-o", help="Output file")
    cmd.add_argument("--no-ai-check", action="store_true", help="Skip AI phrasing check")

    # Anti-AI editing
    cmd = parser.add_parser(
        "anti-ai-editing",
        help="Remove AI phrasing from text",
    )
    cmd.add_argument("--input", "-i", required=True, help="Input file")
    cmd.add_argument("--output", "-o", help="Output file (default: <input>.revised.<ext>)")
    cmd.add_argument("--sensitivity", type=float, default=0.7, help="Detection sensitivity")

    # Obsidian init
    cmd = parser.add_parser(
        "obsidian-init",
        help="Bootstrap Obsidian knowledge base",
    )
    cmd.add_argument("--vault", "-v", required=True, help="Obsidian vault path")
