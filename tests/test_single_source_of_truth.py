"""Every fact in Berb has one owner. These tests fail when a second copy appears.

The owners are listed in CLAUDE.md under "Single Source of Truth".
"""

from __future__ import annotations

import ast
import inspect
import re
from collections import defaultdict
from functools import cache
from pathlib import Path

import pytest
import yaml

from berb import config as berb_config
from berb.llm.pricing import PricingTable
from berb.llm.registry import STAGE_TASKS, TASK_PROFILES
from berb.metaclaw_bridge.stage_skill_map import STAGE_SKILL_MAP
from berb.pipeline.stages import STAGE_NAMES, Stage
from berb.prompts import PromptManager

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "berb"


@cache
def _sources() -> dict[str, ast.Module]:
    return {
        path.relative_to(ROOT).as_posix(): ast.parse(path.read_text(encoding="utf-8"))
        for path in sorted(PACKAGE.rglob("*.py"))
    }


def _files_with_string(pattern: str) -> set[str]:
    """Files holding a matching string literal; docstrings and comments don't count."""
    found = set()
    for name, tree in _sources().items():
        docs = {
            id(node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        }
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docs
                and re.search(pattern, node.value)
            ):
                found.add(name)
    return found


# --- configuration -----------------------------------------------------------


def _parsers() -> list[tuple[str, type]]:
    pairs = []
    for name, func in inspect.getmembers(berb_config, inspect.isfunction):
        if not re.fullmatch(r"_parse_\w+", name):
            continue
        cls = getattr(berb_config, str(inspect.signature(func).return_annotation), None)
        if inspect.isclass(cls) and len(inspect.signature(func).parameters) == 1:
            pairs.append((name, cls))
    return pairs


def test_config_parsers_are_found() -> None:
    assert len(_parsers()) > 30


@pytest.mark.parametrize(("parser", "cls"), _parsers())
def test_parser_defaults_are_the_class_defaults(parser: str, cls: type) -> None:
    """A section that is present but sets nothing behaves like an absent one."""
    try:
        default = cls()
    except TypeError:
        pytest.skip("the class has required fields")
    # The unknown key gets past the parsers' `if not data` shortcut.
    assert getattr(berb_config, parser)({"_unknown": 1}) == default


def test_example_configs_agree_where_they_overlap() -> None:
    def flatten(node: dict, prefix: str = "") -> dict[str, object]:
        flat: dict[str, object] = {}
        for key, value in node.items():
            if isinstance(value, dict):
                flat |= flatten(value, f"{prefix}{key}.")
            else:
                flat[prefix + key] = value
        return flat

    arc, berb = (
        flatten(yaml.safe_load((ROOT / "configs" / name).read_text(encoding="utf-8")))
        for name in ("config.arc.example.yaml", "config.berb.example.yaml")
    )
    differing = {key for key in arc.keys() & berb.keys() if arc[key] != berb[key]}
    # Deliberate: one example is for premium models on Windows, one for budget models on Linux.
    assert differing <= {
        "llm.primary_model",
        "llm.fallback_models",
        "experiment.sandbox.python_path",
    }


# --- stages ------------------------------------------------------------------


def test_stage_names_are_listed_once() -> None:
    names = {stage.name for stage in Stage} | set(STAGE_NAMES.values())
    offenders = set()
    for file, tree in _sources().items():
        if file == "berb/pipeline/stages.py":
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                # A table that gives each stage its own data is not a stage list.
                if not all(isinstance(value, ast.Constant) for value in node.values):
                    continue
                items = [*node.keys, *node.values]
            elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                items = node.elts
            else:
                continue
            hits = {item.value for item in items if isinstance(item, ast.Constant)} & names
            # Half of the stages or more is a stage list, not a selection.
            if len(hits) >= len(Stage) / 2:
                offenders.add(f"{file}:{node.lineno}")
    assert offenders == set()


def test_skill_map_names_real_stages() -> None:
    assert STAGE_SKILL_MAP.keys() <= set(STAGE_NAMES.values())


# --- models and providers ----------------------------------------------------


def test_every_model_berb_picks_has_a_price() -> None:
    prices = PricingTable()
    chosen = {model for profile in TASK_PROFILES.values() for model in profile.chain}
    assert set(STAGE_TASKS.values()) <= TASK_PROFILES.keys()
    assert {model for model in chosen if prices.get_price(model) is None} == set()


def test_model_prices_are_only_in_the_catalogue() -> None:
    """No other module may map model ids to numbers that look like prices."""
    model_id = re.compile(r"^([\w.-]+/)?(gpt|claude|gemini|deepseek|sonar|grok|qwen|kimi|o[134])\b")
    price_word = re.compile(r"cost|price|pricing|per_1|input|output", re.I)
    offenders = set()
    for file, tree in _sources().items():
        if file == "berb/llm/openrouter_models_data.py":
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values, strict=True):
                if not (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and model_id.match(key.value)
                ):
                    continue
                is_pair = isinstance(value, ast.Tuple) and all(
                    isinstance(e, ast.Constant) and isinstance(e.value, (int, float))
                    for e in value.elts
                )
                is_price_row = isinstance(value, ast.Dict) and any(
                    isinstance(k, ast.Constant) and price_word.search(str(k.value))
                    for k in value.keys
                )
                if is_pair or is_price_row:
                    offenders.add(f"{file}:{key.lineno}")
    assert offenders == set()


def test_provider_addresses_are_only_in_the_presets() -> None:
    hosts = (
        r"https://(openrouter\.ai/api/v1|"
        r"api\.(openai|anthropic|deepseek|perplexity|minimax|x)\.(com|ai|io))"
    )
    assert _files_with_string(hosts) == {"berb/llm/__init__.py"}


def test_scholarly_addresses_are_only_in_endpoints() -> None:
    hosts = (
        r"https?://(api\.openalex\.org/works|api\.crossref\.org/works"
        r"|api\.semanticscholar\.org/graph|export\.arxiv\.org/api)"
    )
    assert _files_with_string(hosts) == {"berb/literature/endpoints.py"}


# --- prompts and version -----------------------------------------------------


def test_prompt_template_is_generated_from_the_code(tmp_path: Path) -> None:
    PromptManager().export_yaml(tmp_path / "now.yaml")
    template = yaml.safe_load((ROOT / "prompts.default.yaml").read_text(encoding="utf-8"))
    current = yaml.safe_load((tmp_path / "now.yaml").read_text(encoding="utf-8"))
    assert template == current, "run: python scripts/export_prompts.py"


def test_version_is_written_once() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'^dynamic = \[.*"version".*\]', pyproject, re.M)
    assert not re.search(r"^version\s*=", pyproject, re.M)


# --- code --------------------------------------------------------------------


def test_config_classes_are_defined_only_in_config() -> None:
    owned = {
        node.name
        for node in ast.walk(_sources()["berb/config.py"])
        if isinstance(node, ast.ClassDef)
    }
    offenders = {
        f"{file}:{node.name}"
        for file, tree in _sources().items()
        if file != "berb/config.py"
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name in owned
    }
    # A different thing with the same name: the options of one document export,
    # not the `export` section of the config file.
    assert offenders <= {"berb/export/multi_format.py:ExportConfig"}


def test_no_function_is_copied() -> None:
    bodies: dict[str, list[str]] = defaultdict(list)
    for file, tree in _sources().items():
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = node.body[1:] if ast.get_docstring(node) else node.body
            # Below about ten lines, two functions can be alike by chance.
            if sum(1 for stmt in body for _ in ast.walk(stmt)) > 60:
                dump = "".join(ast.dump(stmt) for stmt in body)
                bodies[dump].append(f"{file}:{node.lineno} {node.name}")
    assert [copies for copies in bodies.values() if len(copies) > 1] == []
