"""Tests for topic keyword matching and the routing that depends on it."""

from __future__ import annotations

import pytest

from berb.data import detect_frameworks
from berb.pipeline._domain import _detect_domain
from berb.utils.keywords import mentions


@pytest.mark.parametrize(
    ("text", "keyword"),
    [
        ("GANs for images", "gan"),
        ("CycleGAN", "gan"),
        ("DistilBERT", "bert"),
        ("BERTScore as a metric", "bert"),
        ("Qwen2.5 on edge devices", "qwen"),
        ("TinyLlama", "llama"),
        ("Phi-3 mini", "phi"),
        ("We prove it", "prove"),
        ("LLM agents", "LLM"),
        ("biomolecular design", "molecular"),
    ],
)
def test_keyword_is_mentioned(text, keyword):
    assert mentions(text, keyword)


@pytest.mark.parametrize(
    ("text", "keyword"),
    [
        ("organ transplant", "gan"),
        ("ORGANIC CHEMISTRY", "gan"),
        ("improve", "prove"),
        ("disease", "ase"),
        ("economics", "omics"),
        ("activity", "vit"),
        ("exploration", "lora"),
        ("anything", ""),
    ],
)
def test_keyword_inside_another_word_is_not_mentioned(text, keyword):
    assert not mentions(text, keyword)


def test_improve_does_not_make_a_topic_mathematical():
    assert _detect_domain("Improve crop yield prediction with satellite images")[0] == "ml"
    assert _detect_domain("Prove the convergence of an operator")[0] == "mathematics"
    assert _detect_domain("anything", ("CycleGAN",))[0] == "ml"


def test_exploration_does_not_load_lora_docs():
    assert detect_frameworks("Efficient exploration with sparse rewards") == []
    assert detect_frameworks("LoRA adapters") == ["peft"]
