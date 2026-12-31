"""berb/audit/reproducibility.py — write_reproducibility_files.

Scoped to what P2 actually adds: environment.yml/Dockerfile/requirements.txt
existing, and metadata.json carrying a real git SHA and the run's config.
The pre-existing ReproducibilityGenerator (fake cost/trace data) is
deliberately not exercised here or wired into the pipeline — see the
docstring on write_reproducibility_files.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

from berb.audit.reproducibility import (
    generate_reproducibility_package,
    git_commit_sha,
    write_reproducibility_files,
)


def test_write_reproducibility_files_writes_expected_set(tmp_path) -> None:
    written = write_reproducibility_files(
        tmp_path, "run-123", {"export": {"target_conference": "neurips"}}
    )

    assert set(written) == {
        "environment.yml",
        "requirements.txt",
        "Dockerfile",
        "metadata.json",
    }
    for name in written:
        assert (tmp_path / name).exists()


def test_metadata_carries_run_id_and_config() -> None:
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        write_reproducibility_files(Path(d), "run-abc", {"export": {"target_conference": "icml"}})
        metadata = json.loads((Path(d) / "metadata.json").read_text(encoding="utf-8"))

    assert metadata["run_id"] == "run-abc"
    assert metadata["config"] == {"export": {"target_conference": "icml"}}
    assert "git_commit" in metadata


def test_metadata_config_survives_unserializable_values() -> None:
    """dataclasses.asdict(RCConfig) can carry enums/paths; json.dumps(default=str)
    is the same escape hatch runner.py already uses for cost_report.json."""
    import tempfile
    from pathlib import Path

    class Weird:
        def __str__(self) -> str:
            return "weird-value"

    with tempfile.TemporaryDirectory() as d:
        write_reproducibility_files(Path(d), "run-xyz", {"thing": Weird()})
        metadata = json.loads((Path(d) / "metadata.json").read_text(encoding="utf-8"))

    assert metadata["config"] == {"thing": "weird-value"}


def test_git_commit_sha_returns_str_or_none() -> None:
    sha = git_commit_sha()
    assert sha is None or (isinstance(sha, str) and len(sha) == 40)


def test_metadata_holds_no_credentials(tmp_path) -> None:
    secret = "test-SECRET-VALUE"
    write_reproducibility_files(
        tmp_path,
        "r",
        {
            "a": ({"auth_token": secret, "api_key_env": "OPENAI_API_KEY", "max_tokens": 5},),
            "api_keys": {"backup_api_key": [secret]},
            "git_url": f"https://git:p@{secret}@git.overleaf.com/1",
            "base_url": f"https://host/v1?api_key={secret}&v=2",
            "setup_commands": [f"export HF_TOKEN='{secret}' && pip install x"],
            "notifications": {"channel": "webhook", "target": f"https://hooks.test/{secret}"},
        },
    )
    text = (tmp_path / "metadata.json").read_text(encoding="utf-8")
    assert secret not in text
    config = json.loads(text)["config"]
    assert config["a"] == [{"auth_token": "", "api_key_env": "OPENAI_API_KEY", "max_tokens": 5}]
    assert config["git_url"] == "https://git.overleaf.com/1"
    assert config["base_url"] == "https://host/v1?api_key=&v=2"
    assert config["setup_commands"] == ["export HF_TOKEN='' && pip install x"]
    assert config["notifications"] == {"channel": "webhook", "target": ""}


def test_packaged_run_holds_no_api_key(tmp_path) -> None:
    """The whole path: a key written directly in the config, then the deliverables folder."""
    from berb.config import RCConfig
    from berb.pipeline.packaging import package_deliverables

    secret = "test-SECRET-VALUE"
    cfg = RCConfig.load(Path("config.berb.yaml"), check_paths=False)
    cfg = dataclasses.replace(cfg, llm=dataclasses.replace(cfg.llm, api_key=secret))
    (tmp_path / "stage-22").mkdir()
    (tmp_path / "stage-22" / "paper.tex").write_text("x", encoding="utf-8")
    dest = package_deliverables(tmp_path, "rc-1", cfg)
    files = [f for f in dest.rglob("*") if f.is_file()]
    assert dest / "metadata.json" in files
    assert not [f.name for f in files if secret.encode() in f.read_bytes()]


async def test_generated_package_holds_no_credentials(tmp_path) -> None:
    secret = "test-SECRET-VALUE"
    config = {"llm": {"api_key": secret, "models": ("a", "b")}}
    await generate_reproducibility_package("r", {}, [], config, tmp_path)
    metadata = json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["config"] == {"llm": {"api_key": "", "models": ["a", "b"]}}
