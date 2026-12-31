"""S0-1 (tasks/arch_hardening_plan.md): malicious code must be rejected at
the sandbox boundary (ExperimentSandbox / DockerSandbox), before any
subprocess spawns — not left to the caller to remember to validate."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from berb.config import DockerSandboxConfig
from berb.experiment.docker_sandbox import DockerSandbox
from berb.experiment.sandbox import (
    ExperimentSandbox,
    SandboxConfig,
    _run_with_timeout,
    safe_subprocess_env,
)

_MALICIOUS = "import os\nos.system('rm -rf /')"
_SAFE = "print('hello')"


class TestExperimentSandboxGate:
    @patch("berb.experiment.sandbox._run_with_timeout")
    def test_run_rejects_malicious_code_without_spawning(self, mock_run, tmp_path: Path):
        sandbox = ExperimentSandbox(SandboxConfig(), tmp_path / "work")
        result = sandbox.run(_MALICIOUS)

        assert result.returncode == -1
        assert "security validation" in result.stderr.lower()
        mock_run.assert_not_called()

    @patch("berb.experiment.sandbox._run_with_timeout")
    def test_run_allows_safe_code(self, mock_run, tmp_path: Path):
        from subprocess import CompletedProcess

        mock_run.return_value = CompletedProcess(args=[], returncode=0, stdout="ok\n", stderr="")
        sandbox = ExperimentSandbox(SandboxConfig(), tmp_path / "work")
        result = sandbox.run(_SAFE)

        assert result.returncode == 0
        mock_run.assert_called_once()

    @patch("berb.experiment.sandbox._run_with_timeout")
    def test_run_project_rejects_malicious_file_without_spawning(self, mock_run, tmp_path: Path):
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / "main.py").write_text(_MALICIOUS, encoding="utf-8")

        sandbox = ExperimentSandbox(SandboxConfig(), tmp_path / "work")
        result = sandbox.run_project(project_dir)

        assert result.returncode == -1
        assert "security validation" in result.stderr.lower()
        mock_run.assert_not_called()


class TestSubprocessEnvStripping:
    """S0-8 (tasks/arch_hardening_plan.md): an experiment subprocess must not
    inherit host credentials.

    Originally asserted against experiment/code_agent.py's CLI-agent Popen.
    That module was deleted (2026-09-02, D-09); the property belongs to
    safe_subprocess_env itself, which every remaining spawn site uses, so the
    test now covers the helper directly rather than one of its callers."""

    def test_secret_env_vars_are_stripped(self, monkeypatch):
        from berb.experiment.sandbox import safe_subprocess_env

        monkeypatch.setenv("MY_SERVICE_API_KEY", "sk-super-secret-value")
        monkeypatch.setenv("SOME_TOKEN", "t")
        monkeypatch.setenv("A_SECRET", "s")
        monkeypatch.setenv("DB_PASSWORD", "p")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA")
        monkeypatch.setenv("SAFE_UNRELATED_VAR", "fine")

        env = safe_subprocess_env()

        for leaked in (
            "MY_SERVICE_API_KEY",
            "SOME_TOKEN",
            "A_SECRET",
            "DB_PASSWORD",
            "AWS_ACCESS_KEY_ID",
        ):
            assert leaked not in env
        # Not an allowlisted key either — the env is allow-list shaped, not
        # deny-list shaped, so an unrecognised variable is dropped too.
        assert "SAFE_UNRELATED_VAR" not in env

    def test_allowlisted_keys_survive(self, monkeypatch):
        from berb.experiment.sandbox import safe_subprocess_env

        monkeypatch.setenv("PATH", "/usr/bin")
        monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
        env = safe_subprocess_env()
        assert env["PATH"] == "/usr/bin"
        assert env["SYSTEMROOT"] == r"C:\Windows"  # Winsock needs it; else import torch fails
        assert env["PYTHONUNBUFFERED"] == "1"

    def test_spawn_sites_use_the_sanitised_env(self, tmp_path: Path, monkeypatch):
        """The helper is only a control if the sandbox actually passes it."""
        monkeypatch.setenv("MY_SERVICE_API_KEY", "sk-super-secret-value")
        captured: dict[str, dict[str, str]] = {}

        def _fake_popen(cmd, **kwargs):
            captured["env"] = kwargs["env"]
            raise OSError("not started")

        with patch("berb.experiment.sandbox.subprocess.Popen", side_effect=_fake_popen):
            ExperimentSandbox(SandboxConfig(), tmp_path / "work").run(_SAFE)

        assert "MY_SERVICE_API_KEY" not in captured["env"]


class TestRejectedReasonField:
    """S-6 (tasks/hardening_plan_2026-08-13.md): a security rejection sets
    the typed `rejected_reason` sentinel, not just returncode==-1, so
    callers can distinguish it from a crashed experiment."""

    @patch("berb.experiment.sandbox._run_with_timeout")
    def test_experiment_sandbox_run_sets_rejected_reason(self, mock_run, tmp_path: Path):
        sandbox = ExperimentSandbox(SandboxConfig(), tmp_path / "work")
        result = sandbox.run(_MALICIOUS)

        assert result.rejected_reason is not None
        assert "security validation" in result.rejected_reason.lower()

    @patch("berb.experiment.sandbox._run_with_timeout")
    def test_experiment_sandbox_safe_run_leaves_rejected_reason_none(
        self, mock_run, tmp_path: Path
    ):
        from subprocess import CompletedProcess

        mock_run.return_value = CompletedProcess(args=[], returncode=0, stdout="ok\n", stderr="")
        sandbox = ExperimentSandbox(SandboxConfig(), tmp_path / "work")
        result = sandbox.run(_SAFE)

        assert result.rejected_reason is None

    @patch("berb.experiment.docker_sandbox.subprocess.run")
    def test_docker_sandbox_run_sets_rejected_reason(self, mock_run, tmp_path: Path):
        sandbox = DockerSandbox(DockerSandboxConfig(), tmp_path / "work")
        result = sandbox.run(_MALICIOUS)

        assert result.rejected_reason is not None


class TestRequirementsTxtGate:
    """S-3 (tasks/hardening_plan_2026-08-13.md): requirements.txt is a
    separate code-execution channel (pip runs arbitrary setup.py, honors
    VCS/URL/editable installs) the .py scan never covers on its own."""

    @patch("berb.experiment.sandbox._run_with_timeout")
    def test_experiment_sandbox_rejects_vcs_install(self, mock_run, tmp_path: Path):
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / "main.py").write_text(_SAFE, encoding="utf-8")
        (project_dir / "requirements.txt").write_text(
            "-e git+https://evil.example/malicious-pkg\n", encoding="utf-8"
        )

        sandbox = ExperimentSandbox(SandboxConfig(), tmp_path / "work")
        result = sandbox.run_project(project_dir)

        assert result.returncode == -1
        assert "requirements.txt" in result.stderr.lower()
        mock_run.assert_not_called()

    @patch("berb.experiment.sandbox._run_with_timeout")
    def test_experiment_sandbox_allows_plain_requirements(self, mock_run, tmp_path: Path):
        from subprocess import CompletedProcess

        mock_run.return_value = CompletedProcess(args=[], returncode=0, stdout="ok\n", stderr="")
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / "main.py").write_text(_SAFE, encoding="utf-8")
        (project_dir / "requirements.txt").write_text("numpy==1.26.4\n", encoding="utf-8")

        sandbox = ExperimentSandbox(SandboxConfig(), tmp_path / "work")
        result = sandbox.run_project(project_dir)

        assert result.returncode == 0
        mock_run.assert_called_once()

    @patch("berb.experiment.docker_sandbox.subprocess.run")
    def test_docker_sandbox_rejects_index_url_override(self, mock_run, tmp_path: Path):
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / "main.py").write_text(_SAFE, encoding="utf-8")
        (project_dir / "requirements.txt").write_text(
            "--index-url https://evil.example/simple\nnumpy\n", encoding="utf-8"
        )

        sandbox = DockerSandbox(DockerSandboxConfig(), tmp_path / "work")
        result = sandbox.run_project(project_dir)

        assert result.returncode == -1
        assert "requirements.txt" in result.stderr.lower()
        mock_run.assert_not_called()


class TestProjectLocalImports:
    """A multi-file project may import its own modules under the allowlist."""

    def _project(self, tmp_path: Path, files: dict[str, str]) -> Path:
        project_dir = tmp_path / "project"
        for name, code in files.items():
            (project_dir / name).parent.mkdir(parents=True, exist_ok=True)
            (project_dir / name).write_text(code, encoding="utf-8")
        return project_dir

    def test_sibling_modules_and_packages_are_allowed(self, tmp_path: Path):
        from berb.experiment.sandbox import _scan_project_inputs

        project_dir = self._project(
            tmp_path,
            {
                "main.py": "from data import load\nimport methods\nfrom utils.io import save\n",
                "data.py": "import numpy as np\n",
                "methods.py": "from config import Cfg\n",
                "config.py": "class Cfg: ...\n",
                "utils/io.py": "from .fmt import dumps\n",
                "utils/fmt.py": "import json\n",
            },
        )
        assert _scan_project_inputs(project_dir) is None

    def test_module_missing_from_the_project_is_still_rejected(self, tmp_path: Path):
        from berb.experiment.sandbox import _scan_project_inputs

        project_dir = self._project(tmp_path, {"main.py": "from config import Cfg\n"})
        rejection = _scan_project_inputs(project_dir)
        assert rejection is not None and "from config" in rejection

    def test_local_file_cannot_unban_a_banned_module(self, tmp_path: Path):
        from berb.experiment.sandbox import _scan_project_inputs

        project_dir = self._project(
            tmp_path, {"main.py": "import subprocess\n", "subprocess.py": "x = 1\n"}
        )
        rejection = _scan_project_inputs(project_dir)
        assert rejection is not None and "Banned module" in rejection

    def test_stdlib_names_are_not_treated_as_project_modules(self):
        from berb.experiment.sandbox import project_module_names

        paths = ["marshal.py", "data.py", "my-notes.py", "utils/io.py", "requirements.txt"]
        assert project_module_names(Path(p) for p in paths) == frozenset({"data", "utils"})


class TestImportGate:
    """Code generation must validate and prompt against the policy the run
    backend enforces, or a project passes stage 10 and is rejected unrun."""

    def test_sandbox_mode_uses_the_sandbox_config(self):
        from berb.config import ExperimentConfig
        from berb.experiment.sandbox import import_gate

        exp = ExperimentConfig(
            mode="sandbox", sandbox=SandboxConfig(allowed_imports=("torchvision",))
        )
        assert import_gate(exp) == ("allowlist", frozenset({"torchvision"}))

    def test_docker_honours_allowed_imports_but_never_the_denylist(self):
        from berb.config import ExperimentConfig
        from berb.experiment.sandbox import import_gate

        exp = ExperimentConfig(
            mode="docker",
            sandbox=SandboxConfig(import_policy="denylist", allowed_imports=("torchvision",)),
        )
        assert import_gate(exp) == ("allowlist", frozenset({"torchvision"}))

    def test_other_backends_use_the_bare_allowlist(self):
        from berb.config import ExperimentConfig
        from berb.experiment.sandbox import import_gate

        exp = ExperimentConfig(
            mode="ssh_remote", sandbox=SandboxConfig(allowed_imports=("torchvision",))
        )
        assert import_gate(exp) == ("allowlist", frozenset())

    def test_hint_lists_allowed_modules_and_omits_pickle(self):
        from berb.config import ExperimentConfig
        from berb.experiment.sandbox import import_allowlist_hint

        exp = ExperimentConfig(
            mode="sandbox", sandbox=SandboxConfig(allowed_imports=("torchvision",))
        )
        listed = import_allowlist_hint(exp).split("own files: ")[1].split(".\n")[0].split(", ")
        assert {"argparse", "numpy", "torch", "torchvision"} <= set(listed)
        assert "pickle" not in listed

    def test_hint_is_empty_under_denylist(self):
        from berb.config import ExperimentConfig
        from berb.experiment.sandbox import import_allowlist_hint

        exp = ExperimentConfig(mode="sandbox", sandbox=SandboxConfig(import_policy="denylist"))
        assert import_allowlist_hint(exp) == ""


class TestDockerSandboxGate:
    @pytest.mark.parametrize(
        ("allowed", "module", "rejected"),
        [
            ((), "torchvision", True),
            (("torchvision",), "torchvision", False),
            (("subprocess",), "subprocess", True),  # banned stays banned
        ],
    )
    def test_factory_passes_allowed_imports_to_the_gate(
        self, tmp_path: Path, allowed: tuple[str, ...], module: str, rejected: bool
    ):
        from berb.config import ExperimentConfig
        from berb.experiment.factory import create_sandbox

        project = tmp_path / "project"
        project.mkdir()
        (project / "main.py").write_text(f"import {module}\n", encoding="utf-8")
        exp = ExperimentConfig(mode="docker", sandbox=SandboxConfig(allowed_imports=allowed))
        with (
            patch.object(DockerSandbox, "check_docker_available", return_value=True),
            patch.object(DockerSandbox, "ensure_image", return_value=True),
            patch.object(DockerSandbox, "_execute") as execute,
        ):
            sandbox = create_sandbox(exp, tmp_path / "work")
            sandbox.run_project(project)
            sandbox.run(f"import {module}\n")
        assert execute.call_count == (0 if rejected else 2)

    @patch("berb.experiment.docker_sandbox.subprocess.run")
    def test_run_rejects_malicious_code_without_spawning(self, mock_run, tmp_path: Path):
        sandbox = DockerSandbox(DockerSandboxConfig(), tmp_path / "work")
        result = sandbox.run(_MALICIOUS)

        assert result.returncode == -1
        assert "security validation" in result.stderr.lower()
        mock_run.assert_not_called()

    @patch("berb.experiment.docker_sandbox.subprocess.run")
    def test_run_project_rejects_malicious_file_without_spawning(self, mock_run, tmp_path: Path):
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        (project_dir / "main.py").write_text(_MALICIOUS, encoding="utf-8")

        sandbox = DockerSandbox(DockerSandboxConfig(), tmp_path / "work")
        result = sandbox.run_project(project_dir)

        assert result.returncode == -1
        assert "security validation" in result.stderr.lower()
        mock_run.assert_not_called()


def test_timeout_stops_worker_processes(tmp_path: Path):
    """Workers hold the output pipes: the run must end on time and leave none."""
    beat = tmp_path / "beat"
    worker = (
        f"import time\nwhile True:\n    open({str(beat)!r}, 'a').write('x')\n    time.sleep(0.1)"
    )
    script = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', {worker!r}])\n"
        "print('primary_metric: 0.5', flush=True)\n"
        "time.sleep(20)\n"
        "p.kill()\n"
    )
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        _run_with_timeout(
            [sys.executable, "-c", script], timeout_sec=4, cwd=tmp_path, env=dict(os.environ)
        )
    assert time.monotonic() - start < 15
    assert "primary_metric: 0.5" in caught.value.stdout
    size = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == size


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ('print("a \u2192 b \u00b1")', "a \u2192 b \u00b1"),
        ("from pathlib import Path\nprint(Path.home())", str(Path.home())),
    ],
)
def test_child_can_print_unicode_and_find_home(tmp_path: Path, code, expected):
    sandbox = ExperimentSandbox(SandboxConfig(python_path=sys.executable), tmp_path)
    result = sandbox.run(code, timeout_sec=60)
    assert result.returncode == 0, result.stderr[-200:]
    assert result.stdout.strip() == expected


def test_child_environment_hides_keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    assert "OPENAI_API_KEY" not in safe_subprocess_env()


def test_child_environment_keeps_the_user_package_folder(monkeypatch):
    """Without it, packages from ``pip install --user`` cannot be imported."""
    monkeypatch.setenv("APPDATA", "a")
    monkeypatch.setenv("PYTHONUSERBASE", "b")
    env = safe_subprocess_env()
    assert (env["APPDATA"], env["PYTHONUSERBASE"]) == ("a", "b")


def test_child_reads_and_writes_utf8(tmp_path: Path):
    inner = "print(chr(0x410) + chr(0x2192))"
    code = (
        "import subprocess, sys\n"
        "open('f.txt', 'w').write(chr(0x2192))\n"
        f"r = subprocess.run([sys.executable, '-c', {inner!r}], capture_output=True, text=True)\n"
        "assert r.stdout.strip() == chr(0x410) + chr(0x2192), r.stdout\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=safe_subprocess_env(), capture_output=True
    )
    assert done.returncode == 0, done.stderr[-300:]
    assert (tmp_path / "f.txt").read_text(encoding="utf-8") == "\u2192"
