"""_chat_with_prompt image support (PaperOrchestra PR1)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from berb.llm.client import LLMResponse
from berb.pipeline._prompt_helpers import _chat_with_prompt

_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7\x9a\xa0\xa0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _LLM:
    def __init__(self, model: str) -> None:
        self.config = SimpleNamespace(primary_model=model)
        self.messages: list[dict] = []

    def chat(self, messages, **kwargs):
        self.messages = messages
        return LLMResponse(content="ok", model="m")


@pytest.fixture()
def png(tmp_path: Path) -> Path:
    p = tmp_path / "a.png"
    p.write_bytes(_PNG)
    return p


def test_no_images_keeps_string_content() -> None:
    llm = _LLM("unknown-model")
    _chat_with_prompt(llm, "sys", "hello")
    assert llm.messages[-1] == {"role": "user", "content": "hello"}


def test_images_become_multimodal_parts(png: Path, monkeypatch) -> None:
    monkeypatch.setattr("berb.llm.vision.model_supports_vision", lambda m: True)
    llm = _LLM("vision-model")
    _chat_with_prompt(llm, "sys", "describe", images=[png])
    content = llm.messages[-1]["content"]
    assert isinstance(content, list) and content[0] == {"type": "text", "text": "describe"}
    assert len(content) == 2


def test_images_dropped_for_text_only_model(png: Path, monkeypatch) -> None:
    monkeypatch.setattr("berb.llm.vision.model_supports_vision", lambda m: False)
    llm = _LLM("text-model")
    _chat_with_prompt(llm, "", "describe", images=[png])
    assert llm.messages[-1] == {"role": "user", "content": "describe"}
