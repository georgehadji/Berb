"""Numerical studies get prompts and choices that fit physics, not machine learning."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from berb.pipeline import iterative
from berb.pipeline._domain import NUMERICAL_STUDY_PROMPTS, is_numerical_study
from berb.pipeline.stage_impls import _execution, _literature, _refinement, _synthesis
from berb.prompts import _DEFAULT_BLOCKS, _DEFAULT_STAGES, _DEFAULT_SUB_PROMPTS, PromptManager
from berb.review.ensemble import REVIEWER_PERSONAS, numerical_study_personas
from berb.templates.results_table_builder import _find_best

MAP_TOPIC = "Which modulation spectrum sets transport through cantori of the Chirikov standard map?"
ML_TOPIC = "Contrastive pretraining for image classification with vision transformers"
ML_WORDS = re.compile(
    r"NeurIPS|ICML|ICLR|CIFAR|ImageNet|\bSOTA\b|\bML\b|state-of-the-art|fine-tun", re.IGNORECASE
)
OVERRIDES: dict[str, Any] = yaml.safe_load(NUMERICAL_STUDY_PROMPTS.read_text(encoding="utf-8"))


def test_which_topics_are_numerical_studies():
    assert is_numerical_study(MAP_TOPIC)
    assert not is_numerical_study(ML_TOPIC)


@pytest.mark.parametrize(
    ("section", "defaults"),
    [
        ("stages", _DEFAULT_STAGES),
        ("sub_prompts", _DEFAULT_SUB_PROMPTS),
        ("blocks", _DEFAULT_BLOCKS),
    ],
)
def test_each_override_replaces_a_prompt_that_exists(section, defaults):
    assert set(OVERRIDES[section]) <= set(defaults)


def _placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{([a-z_]+)\}", text))


def test_stage_overrides_use_only_variables_the_stage_passes():
    for name, entry in OVERRIDES["stages"].items():
        default = _DEFAULT_STAGES[name]
        known = _placeholders(default["user"] + default["system"])
        used = _placeholders(entry.get("user", "") + entry.get("system", ""))
        # Values that every caller of these stages passes, unused by the default text.
        known |= {"hypothesis_gen": {"topic"}, "result_analysis": {"metric_key"}}.get(name, set())
        assert used <= known, name


def test_overrides_do_not_speak_of_machine_learning_venues():
    prompts = PromptManager(NUMERICAL_STUDY_PROMPTS)
    for name in OVERRIDES["stages"]:
        entry = OVERRIDES["stages"][name]
        text = "".join(str(entry.get(part, "")) for part in ("system", "user"))
        assert not ML_WORDS.search(text), name
    for name in OVERRIDES["blocks"]:
        assert not ML_WORDS.search(prompts.block(name)), name


def test_a_later_override_file_wins(tmp_path):
    custom = tmp_path / "mine.yaml"
    custom.write_text("blocks:\n  title_guidelines: mine\n", encoding="utf-8")
    prompts = PromptManager(NUMERICAL_STUDY_PROMPTS, custom)
    assert prompts.block("title_guidelines") == "mine"
    assert "Chaos" in prompts.block("topic_constraint", topic="t")


def test_reviewers_judge_by_the_standards_of_the_field():
    reviewers = numerical_study_personas()
    assert [p.id for p in reviewers] == [p.id for p in REVIEWER_PERSONAS]
    for reviewer in reviewers:
        assert not re.search(r"NeurIPS|\bML\b", reviewer.system_prompt)
        assert "numerical study" in reviewer.system_prompt
    rcfg = SimpleNamespace(loop_personas=("reviewer_3",), reviewer_model="")
    for topic, expected in ((MAP_TOPIC, True), (ML_TOPIC, False)):
        ensemble = _refinement.build_ensemble(object(), rcfg, topic)
        assert ("numerical study" in ensemble._personas[0].system_prompt) is expected


def test_queries_are_not_padded_with_words_of_the_question():
    queries = ["standard map cantori transport"]
    assert _literature._expand_search_queries(queries, MAP_TOPIC) == queries


def test_no_experiment_is_promoted_for_its_metric(tmp_path):
    config = SimpleNamespace(
        research=SimpleNamespace(topic=MAP_TOPIC),
        experiment=SimpleNamespace(metric_key="t", metric_direction="minimize"),
    )
    for stage_dir, value in (("stage-14_v1", 1.0), ("stage-14", 9.0)):
        (tmp_path / stage_dir).mkdir()
        (tmp_path / stage_dir / "experiment_summary.json").write_text(
            json.dumps({"metrics_summary": {"t": {"mean": value}}}), encoding="utf-8"
        )
    iterative._promote_best_stage14(tmp_path, config)
    assert not (tmp_path / "experiment_summary_best.json").exists()


def test_requested_changes_come_from_the_latest_refine_decision(tmp_path):
    assert _execution._requested_changes(tmp_path) == ""
    for version, text in (("v1", "first"), ("v2", "second")):
        folder = tmp_path / f"stage-15_{version}"
        folder.mkdir()
        (folder / "decision.md").write_text(text, encoding="utf-8")
    assert _execution._requested_changes(tmp_path) == "second"


def test_no_case_is_printed_as_the_best():
    cases = [SimpleNamespace(mean=1.0), SimpleNamespace(mean=2.0)]
    assert _find_best(cases, "minimize") == 0
    assert _find_best(cases, "") is None


def test_hypotheses_come_from_one_prompt_with_the_topic(tmp_path):
    asked: list[str] = []

    class Model:
        def chat(self, messages, **_):
            asked.append(messages[0]["content"])
            return SimpleNamespace(content="## Hypothesis 1\nAs stated.")

    config = SimpleNamespace(
        research=SimpleNamespace(topic=MAP_TOPIC, domains=()),
        literature=SimpleNamespace(),
    )
    (tmp_path / "stage-08").mkdir()
    try:
        _synthesis._execute_hypothesis_gen(
            tmp_path / "stage-08",
            tmp_path,
            config,
            None,
            llm=Model(),
            prompts=PromptManager(NUMERICAL_STUDY_PROMPTS),
        )
    except AttributeError:
        pass  # the novelty check after it needs a full configuration
    assert len(asked) == 1
    assert MAP_TOPIC in asked[0]
