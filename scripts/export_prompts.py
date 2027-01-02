"""Regenerate ``prompts.default.yaml`` from ``berb/prompts.py``.

The prompts are defined in ``berb/prompts.py``. The YAML file is a generated
template for users who want to override some of them. Run this after every
change to a prompt; ``tests/test_single_source_of_truth.py`` fails otherwise.

    python scripts/export_prompts.py
"""

from __future__ import annotations

from pathlib import Path

from berb.prompts import PromptManager

TEMPLATE = Path(__file__).resolve().parents[1] / "prompts.default.yaml"

HEADER = """\
# Berb: default prompt templates
#
# GENERATED from berb/prompts.py by scripts/export_prompts.py. Do not edit it
# here: Berb does not read this file, and the next export overwrites it.
#
# To change prompts for your own runs, copy this file, keep only the prompts
# you want to change, and point your config to the copy:
#
#   prompts:
#     custom_file: "my_prompts.yaml"
#
# Template variables use {var_name} syntax. Keep the ones a prompt already has.

"""

if __name__ == "__main__":
    PromptManager().export_yaml(TEMPLATE, header=HEADER)
