"""Tests for berb.commands.claude_scholar."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path

from berb.commands.claude_scholar import cmd_anti_ai_editing


def test_anti_ai_editing_keeps_the_original_file(tmp_path: Path) -> None:
    source = tmp_path / "paper.md"
    text = "This paper delves into data.\n"
    source.write_text(text, encoding="utf-8")

    assert cmd_anti_ai_editing(Namespace(input=str(source), output=None, sensitivity=0.7)) == 0

    assert source.read_text(encoding="utf-8") == text
    assert "delves into" not in (tmp_path / "paper.revised.md").read_text(encoding="utf-8")
