"""Tests for topic keyword matching and the routing that depends on it."""

from __future__ import annotations

import pytest

from berb.data import detect_frameworks
from berb.domains.detector import detect_domain_id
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


DYNAMICS_TOPICS = [
    "Weak chaos near resonances",
    "Stable chaos of asteroids",
    "Symplectic integrators for solar system dynamics",
    "Earth-Moon transfer trajectories",
    "Long-term evolution of cislunar objects",
    "Lunar orbits under solar perturbation",
    "Lidov-Kozai cycles of satellites",
    "Close encounters of near-Earth asteroids",
    "Lifetimes of near Earth objects",
    "Chaos indicators in Hamiltonian systems",
    "Chaotic diffusion in the solar system",
    "Secular resonances and long-term stability of Mercury",
    "Area-preserving maps and the break-up of invariant tori",
    "Standard map and Arnold diffusion in 4D symplectic maps",
    "Lyapunov exponents of conservative dynamical systems",
    "Mean-motion resonances in the asteroid belt",
    "Three-body problem periodic orbits",
    "GALI chaos detection in 3D volume-preserving maps",
    "Hénon-Heiles escape basins",
]


@pytest.mark.parametrize("topic", DYNAMICS_TOPICS)
def test_dynamical_systems_topics_reach_their_own_field(topic):
    domain_id, _, venues = _detect_domain(topic)
    assert domain_id == "dynamics"
    assert "Celestial Mechanics" in venues
    assert detect_domain_id(topic) == "physics_chaos"


@pytest.mark.parametrize(
    "name", ["hamiltonian dynamics", "chaos", "celestial mechanics", "nonlinear dynamics"]
)
def test_configured_field_names_dynamics(name):
    assert _detect_domain("Long-term stability of small bodies", (name,))[0] == "dynamics"


@pytest.mark.parametrize(
    "topic",
    [
        "Machine learning detection of chaos in Hamiltonian systems",
        "Neural networks for classifying near-Earth asteroid orbits",
        "Hamiltonian neural networks for the three-body problem",
        "Symplectic neural networks for long orbit integration",
        "Deep learning chaos indicators for the standard map",
        "Reinforcement learning for Earth-Moon transfers",
        "Graph neural networks that predict Lyapunov exponents",
    ],
)
def test_machine_learning_as_the_method_keeps_the_field(topic):
    assert _detect_domain(topic)[0] == "dynamics"
    assert detect_domain_id(topic) == "physics_chaos"


@pytest.mark.parametrize(
    ("topic", "pipeline_domain", "profile"),
    [
        ("Hamiltonian simulation on quantum computers", "physics", "physics_quantum"),
        ("Hamiltonian Monte Carlo with neural network proposals", "ml", "ml_generic"),
        ("Neural networks that forecast chaotic time series", "ml", "ml_generic"),
        ("Chaos engineering for deep learning systems", "ml", "ml_generic"),
        ("Poincaré embeddings for language models", "ml", "ml_nlp"),
        ("Prove a KAM theorem for degenerate systems", "mathematics", "physics_chaos"),
    ],
)
def test_neighbouring_fields_keep_their_topics(topic, pipeline_domain, profile):
    assert _detect_domain(topic)[0] == pipeline_domain
    assert detect_domain_id(topic) == profile


def test_topic_outranks_words_in_the_hypotheses():
    hypotheses = "A neural network could learn the same boundary."
    assert detect_domain_id("Chaos in symplectic maps", hypotheses) == "physics_chaos"
