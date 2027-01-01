"""Keyword matching for routing by topic."""

from __future__ import annotations

import re

# One list for the two domain tables, so they cannot disagree on this field.
# No bare "hamiltonian": quantum mechanics and Hamiltonian Monte Carlo use it too.
#
# These name a system or a question of the field. A topic with one of them belongs
# here even if its method is machine learning.
DYNAMICS_SUBJECTS: tuple[str, ...] = (
    "celestial mechanic",
    "Hénon",
    "Henon",
    "bifurcation diagram",
    "bifurcation analysis",
    "hamiltonian system",
    "hamiltonian dynamic",
    "hamiltonian mechanic",
    "hamiltonian flow",
    "near-integrable",
    "nearly integrable",
    "non-integrable",
    "nonintegrable",
    "symplectic map",
    "symplectic integrat",
    "area-preserving",
    "volume-preserving",
    "standard map",
    "twist map",
    "logistic map",
    "coupled map",
    "conservative map",
    "iterated map",
    "invariant tor",
    "Arnold diffusion",
    "periodic orbit",
    "escape basin",
    "basins of attraction",
    "orbital resonance",
    "mean-motion resonance",
    "mean motion resonance",
    "secular resonance",
    "three-body problem",
    "n-body problem",
    "the solar system",
    "solar system dynamic",
    "Earth-Moon",
    "cislunar",
    "lunar orbit",
    "orbital dynamic",
    "Lagrangian point",
    "halo orbit",
    "Kozai",
    "near-Earth object",
    "near Earth object",
    "asteroid",
    "Lyapunov exponent",
    "chaos indicator",
    "chaos detection",
    "detection of chaos",
    "weak chaos",
    "stable chaos",
    "chaotic orbit",
    "chaotic diffusion",
    "hamiltonian neural network",
    "symplectic neural network",
)

# The others also occur in machine learning topics, where they do not decide.
DYNAMICS_KEYWORDS: tuple[str, ...] = (
    "dynamical system",
    "nonlinear dynamic",
    "chaos",
    "chaotic",
    "Lyapunov",
    "attractor",
    "Lorenz",
    "Poincaré",
    "invariant manifold",
    "KAM",
    *DYNAMICS_SUBJECTS,
)


def mentions(text: str, keyword: str) -> bool:
    """True if *text* contains *keyword*, ignoring case.

    Short keywords must start a word, or a substring test finds "gan" in "organ"
    and "prove" in "improve". The shortest must also end it, apart from a plural or a number.
    """
    word = keyword.strip().lower()
    if len(word) > 5:
        return word in text.lower()
    if not word:
        return False
    ending = r"s?(?![^\W\d])" if len(word) <= 4 else ""
    if re.search(rf"(?<!\w){re.escape(word)}{ending}", text.lower()):
        return True
    # Compound names show their parts by case: CycleGAN, BERTScore, TinyLlama
    upper, title = re.escape(word.upper()), re.escape(word.capitalize())
    compound = rf"(?<![A-Z]){upper}(?![A-Z](?![a-z]))|(?<![A-Z]){title}(?![a-z])"
    return re.search(compound, text) is not None
