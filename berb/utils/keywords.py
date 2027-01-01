"""Keyword matching for routing by topic."""

from __future__ import annotations

import re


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
