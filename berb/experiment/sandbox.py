"""Sandbox environment for safe experiment code execution."""

from __future__ import annotations

import contextlib
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from berb.config import ExperimentConfig, SandboxConfig
from berb.experiment import julia
from berb.experiment.checks import CHECK_PREFIX, checks_block
from berb.experiment.metrics import is_metric_name
from berb.experiment.validator import (
    COMMON_SCIENCE,
    SAFE_STDLIB,
    validate_code,
    validate_requirements,
)

logger = logging.getLogger(__name__)


def check_code_security(
    code: str,
    *,
    label: str = "code",
    import_policy: str = "allowlist",
    extra_allowed_imports: frozenset[str] = frozenset(),
) -> str | None:
    """Run AST security validation on *code*; return an error message if unsafe.

    This is the single enforcement point for every sandbox backend — each
    run()/run_project() implementation calls this before spawning a
    subprocess, so LLM-generated code that trips a security rule (banned
    import, eval/exec, __builtins__ escape, ...) never reaches subprocess.run.
    Returns None if the code passes (or fails to parse — a syntax error
    can't execute maliciously; it will surface as a runtime SyntaxError).

    *import_policy*/*extra_allowed_imports* (S-2, tasks/hardening_plan_2026-08-13.md):
    default here is "allowlist" — the boundary's own default, independent of
    validate_security()'s conservative "denylist" default, since this
    function *is* the actual security gate. Callers with a SandboxConfig
    should pass its `import_policy`/`allowed_imports` through explicitly.
    """
    validation = validate_code(
        code,
        skip_imports=True,
        import_policy=import_policy,
        extra_allowed_imports=extra_allowed_imports,
    )
    security_errors = [i for i in validation.errors if i.category == "security"]
    if not security_errors:
        return None
    details = "; ".join(f"line {i.line}: {i.message}" for i in security_errors)
    return f"Security validation rejected {label}: {details}"


def project_module_names(paths: Iterable[Path]) -> frozenset[str]:
    """Top-level names a project's files may import from the project itself.

    *paths* are the project's files relative to its root. The entry point
    runs with the project root first on ``sys.path``, so its root ``*.py``
    files and its sub-directories that hold ``.py`` files are importable
    (``from data import load`` in ``main.py``). Allowing them does not widen
    the gate: every one of those files is scanned in the same pass, and a
    banned module name stays banned because that check runs before the
    allowlist. Standard-library names are left out, because a builtin or
    frozen module resolves before ``sys.path``, so a local ``marshal.py``
    would not stop ``import marshal`` reaching the real module.
    """
    names = {p.parts[0] if len(p.parts) > 1 else p.stem for p in paths if p.suffix == ".py"}
    return frozenset(n for n in names if n.isidentifier()) - sys.stdlib_module_names


def import_gate(experiment: ExperimentConfig) -> tuple[str, frozenset[str]]:
    """The ``(import_policy, extra_allowed_imports)`` the run backend enforces.

    The docker backend honours ``experiment.sandbox.allowed_imports`` but always
    keeps the allowlist; ssh_remote and colab_drive scan with the allowlist
    default and no extras. Code generation validates against this, so an import the gate
    would reject is repaired in stage 10 instead of failing unrun in stage 12.
    """
    if experiment.mode == "sandbox":
        return experiment.sandbox.import_policy, frozenset(experiment.sandbox.allowed_imports)
    if experiment.mode == "docker":
        return "allowlist", frozenset(experiment.sandbox.allowed_imports)
    return "allowlist", frozenset()


def import_allowlist_hint(experiment: ExperimentConfig) -> str:
    """Prompt line naming every module the gate accepts; empty under denylist."""
    policy, extra = import_gate(experiment)
    if policy != "allowlist":
        return ""
    modules = ", ".join(sorted(SAFE_STDLIB | COMMON_SCIENCE | extra))
    return (
        "\nIMPORT ALLOWLIST (enforced before the experiment runs): the project may "
        f"import ONLY these modules, plus its own files: {modules}.\n"
        "Any other import, including a standard-library module not listed here, "
        "rejects the whole project before it runs.\n"
    )


def _scan_project_inputs(
    project_dir: Path,
    *,
    import_policy: str = "allowlist",
    extra_allowed_imports: frozenset[str] = frozenset(),
) -> str | None:
    """Validate every executable input in *project_dir* before it is copied
    into a sandbox. Returns the first rejection message, or None if
    everything passes.

    S-3 (tasks/hardening_plan_2026-08-13.md): `check_code_security` only
    scans `*.py` files. `pip install -r requirements.txt` is a separate
    code-execution channel — pip runs arbitrary `setup.py` from any sdist
    and honors VCS/URL/editable/index-url installs — that the .py scan
    never sees. This checks requirements.txt at the same boundary, same
    choke point, so a future third input type has one obvious home instead
    of two copies to keep in sync between ExperimentSandbox and DockerSandbox.
    """
    extra_allowed_imports = extra_allowed_imports | project_module_names(
        p.relative_to(project_dir) for p in project_dir.rglob("*.py")
    )
    for py_file in project_dir.rglob("*.py"):
        try:
            file_code = py_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        security_err = check_code_security(
            file_code,
            label=str(py_file.relative_to(project_dir)),
            import_policy=import_policy,
            extra_allowed_imports=extra_allowed_imports,
        )
        if security_err:
            return security_err

    req_path = project_dir / "requirements.txt"
    if req_path.exists():
        try:
            req_text = req_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        validation = validate_requirements(req_text)
        if not validation.ok:
            details = "; ".join(f"line {i.line}: {i.message}" for i in validation.errors)
            return f"Security validation rejected requirements.txt: {details}"

    return None


# Keys from the host environment that are safe to pass into experiment subprocesses.
# Excludes all *_API_KEY, *_TOKEN, *_SECRET, and *_PASSWORD patterns.
_SAFE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LANGUAGE",
        "TZ",
        "PYTHONPATH",
        "PYTHONDONTWRITEBYTECODE",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "CONDA_DEFAULT_ENV",
        "CUDA_VISIBLE_DEVICES",
        "CUDA_HOME",
        "LD_LIBRARY_PATH",
        "HF_HOME",
        "TRANSFORMERS_CACHE",
        "TORCH_HOME",
        # Windows: without it Winsock fails to initialise (WinError 10106), so
        # `import asyncio` (and with it `import torch`) dies in the child.
        "SYSTEMROOT",
        # Windows: the home directory; Path.home() raises without it.
        "USERPROFILE",
        # Where Python looks for packages from `pip install --user`.
        "APPDATA",
        "PYTHONUSERBASE",
        # Julia: its packages, and on Windows the alias that starts it.
        "JULIA_DEPOT_PATH",
        "LOCALAPPDATA",
    }
)

_SECRET_PATTERNS = ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_CREDENTIAL")


def safe_subprocess_env() -> dict[str, str]:
    """Return a sanitised copy of os.environ safe to pass to experiment subprocesses.

    Strips all credentials (API keys, tokens, secrets, passwords) to prevent
    experiment code from exfiltrating host secrets (S0-8,
    tasks/arch_hardening_plan.md). Public (not `_`-prefixed) because it is a
    security utility any module spawning an experiment subprocess must use;
    `experiment/code_agent.py` was its other caller until that module was
    deleted (2026-09-02, D-09).
    """
    safe: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if key in _SAFE_ENV_KEYS:
            safe[key] = value
        elif any(upper.endswith(p) for p in _SECRET_PATTERNS):
            continue  # drop credential
        elif upper.startswith(("AWS_", "AZURE_", "GOOGLE_", "GCP_", "GITHUB_")):
            continue  # drop cloud credentials
    safe["PYTHONUNBUFFERED"] = "1"
    # The parent decodes UTF-8; a Windows child would use its ANSI code page for
    # output, files and the output of its own subprocesses.
    safe["PYTHONUTF8"] = "1"
    return safe


def validate_entry_point(entry_point: str) -> str | None:
    """Validate *entry_point* syntax (no filesystem access needed).

    Returns an error message if invalid, ``None`` if valid.
    Call this **before** copying files to fail fast on obviously bad input.
    """
    if not entry_point or not entry_point.strip():
        return "Entry point is empty"
    ep = Path(entry_point)
    # SECURITY: pathlib.PureWindowsPath.is_absolute() returns False for
    # POSIX-style absolute paths like "/etc/passwd" (no drive letter means
    # "drive-relative", not absolute, on Windows) — so on Windows this
    # check alone lets sandbox-escaping paths like "/etc/passwd" or
    # "\\Windows\\System32\\..." through. Explicitly reject any entry point
    # starting with '/' or '\' (POSIX/UNC/drive-relative root) in addition
    # to the platform is_absolute() check, so the same input is rejected
    # consistently on every OS.
    if ep.is_absolute() or entry_point.strip().startswith(("/", "\\")):
        return f"Entry point must be a relative path, got: {entry_point}"
    if ".." in ep.parts:
        return f"Entry point must not contain '..': {entry_point}"
    return None


def validate_entry_point_resolved(staging: Path, entry_point: str) -> str | None:
    """Validate that *entry_point* resolves inside *staging*.

    Returns an error message if invalid, ``None`` if valid.
    Call this **after** copying files so that symlinks are resolved against
    the real staging contents.
    """
    resolved = (staging / entry_point).resolve()
    staging_resolved = staging.resolve()
    if not resolved.is_relative_to(staging_resolved):
        return f"Entry point escapes staging directory: {entry_point}"
    return None


# Matches both plain "metric: value" and "condition=xxx metric: value" formats
_FLOAT_RE = r"[+-]?\d+\.?\d*(?:[eE][+-]?\d+)?"
_METRIC_PATTERN = re.compile(rf"^(?:\S+=\S+\s+)?(\w[\w.]*)\s*:\s*({_FLOAT_RE})\s*$")
# R17: Extract per-condition metrics with optional extra tags:
#   "condition=<name> [regime=<r>] [H=<h>] [seed=<s>] metric: value"
# Captures: (condition_name, extra_tags_string, metric_name, value)
_CONDITION_METRIC_PATTERN = re.compile(
    rf"^condition=(\S+)\s+((?:\S+=\S+\s+)*)(\w[\w.]*)\s*:\s*({_FLOAT_RE})\s*$"
)
# R16-1: Ratio format with optional extra tags
_CONDITION_RATIO_PATTERN = re.compile(
    r"^condition=(\S+)\s+((?:\S+=\S+\s+)*)(\w[\w.]*)\s*:\s*(\d+)/(\d+)\s*$"
)
# BUG-181: Parse SUMMARY lines: "SUMMARY condition=X metric=Y mean=M std=S [success_rate=R]"
_SUMMARY_PATTERN = re.compile(
    r"^SUMMARY\s+condition=(\S+)\s+metric=(\S+)\s+mean=("
    + _FLOAT_RE
    + r")\s+std=("
    + _FLOAT_RE
    + r")"
)
# BUG-181: Multi-metric condition line: extract all "metric: value" pairs
_CONDITION_MULTI_METRIC_RE = re.compile(r"(\w[\w.]*)\s*:\s*(" + _FLOAT_RE + r")")


def _to_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


# What a run says in words: the verdict on a hypothesis by its own rule, and what a
# reader has to know about the run, such as a test that was added later.
_STATEMENT_PREFIXES = ("verdict:", "note:")


def extract_statements(stdout: str) -> list[str]:
    """The ``verdict:`` and ``note:`` lines of a run, in order and once each."""
    lines = (line.strip() for line in stdout.splitlines())
    return list(dict.fromkeys(line for line in lines if line.startswith(_STATEMENT_PREFIXES)))


def statements_block(summary: object) -> str:
    """Prompt section with the statements and checks that ``experiment_summary.json`` keeps."""
    statements = summary.get("statements") if isinstance(summary, dict) else None
    if not statements:
        return checks_block(summary)
    return (
        "\n\n## What the Run States About Itself\n"
        "The verdicts follow rules that were fixed before the results; do not change them. "
        "Every note is something the reader of the paper must be told.\n"
        + "".join(f"- {line}\n" for line in statements)
        + checks_block(summary)
    )


def parse_metrics(stdout: str) -> dict[str, float]:
    metrics: dict[str, float] = {}
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith((*_STATEMENT_PREFIXES, CHECK_PREFIX)):
            continue

        # BUG-181: Parse SUMMARY lines first (most reliable, one metric per line)
        # Format: "SUMMARY condition=X metric=Y mean=M std=S [success_rate=R]"
        summary_match = _SUMMARY_PATTERN.match(stripped)
        if summary_match:
            cond_name, metric_name, mean_str, std_str = summary_match.groups()
            if is_metric_name(metric_name):
                try:
                    mean_val = float(mean_str)
                    std_val = float(std_str)
                except ValueError:
                    continue
                if not (math.isnan(mean_val) or math.isinf(mean_val)):
                    metrics[f"{cond_name}/{metric_name}"] = mean_val
                    metrics[f"{cond_name}/{metric_name}_mean"] = mean_val
                    metrics[f"{cond_name}/{metric_name}_std"] = std_val
                    metrics[metric_name] = mean_val
            continue

        # R16-1: Try ratio format first: "condition=X [tags] metric: N/M"
        ratio_match = _CONDITION_RATIO_PATTERN.match(stripped)
        if ratio_match:
            cond_name, extra_tags, name, num, den = ratio_match.groups()
            if is_metric_name(name):
                try:
                    val = float(num) / float(den) if float(den) != 0 else 0.0
                except (ValueError, ZeroDivisionError):
                    continue
                # Build composite key from condition + extra tags
                tag_parts = [cond_name]
                for tag in extra_tags.strip().split():
                    if "=" in tag:
                        tag_parts.append(tag.split("=", 1)[1])
                composite_key = "/".join(tag_parts)
                metrics[f"{composite_key}/{name}"] = val
                metrics[f"{cond_name}/{name}"] = val
                metrics[name] = val
            continue

        # Try condition-prefixed format: "condition=X [tags] metric: value"
        cond_match = _CONDITION_METRIC_PATTERN.match(stripped)
        if cond_match:
            cond_name, extra_tags, name, value = cond_match.groups()
            if is_metric_name(name):
                try:
                    val = float(value)
                except ValueError:
                    continue
                if math.isnan(val) or math.isinf(val):
                    logger.warning("Skipping non-finite metric %s=%s", name, value)
                    continue
                # Build composite key from condition + extra tags
                tag_parts = [cond_name]
                for tag in extra_tags.strip().split():
                    if "=" in tag:
                        tag_parts.append(tag.split("=", 1)[1])
                composite_key = "/".join(tag_parts)
                metrics[f"{composite_key}/{name}"] = val
                metrics[f"{cond_name}/{name}"] = val
                metrics[name] = val
            continue

        # BUG-181: Multi-metric condition line fallback
        # Handles: "condition=X seed=S metric1: v1 metric2: v2 ..."
        # (lines not matched by _CONDITION_METRIC_PATTERN due to multiple metrics)
        if stripped.startswith("condition="):
            _parts = stripped.split()
            _cond = _parts[0].split("=", 1)[1] if "=" in _parts[0] else None
            _seed = None
            for _p in _parts[1:]:
                if _p.startswith("seed="):
                    _seed = _p.split("=", 1)[1]
                    break
            if _cond:
                for _mm in _CONDITION_MULTI_METRIC_RE.finditer(stripped):
                    _mname, _mval_str = _mm.groups()
                    if is_metric_name(_mname):
                        try:
                            _mval = float(_mval_str)
                        except ValueError:
                            continue
                        if math.isnan(_mval) or math.isinf(_mval):
                            continue
                        if _seed is not None:
                            metrics[f"{_cond}/{_seed}/{_mname}"] = _mval
                        metrics[f"{_cond}/{_mname}"] = _mval
                        metrics[_mname] = _mval
                continue

        # Plain format: "metric: value"
        match = _METRIC_PATTERN.match(stripped)
        if match is None:
            continue
        name, value = match.groups()
        if not is_metric_name(name):
            continue
        try:
            val = float(value)
        except ValueError:
            continue
        # R5-3: Skip NaN/Inf values — they indicate divergence
        if math.isnan(val) or math.isinf(val):
            logger.warning("Skipping non-finite metric %s=%s", name, value)
            continue
        metrics[name] = val
    return metrics


def extract_paired_comparisons(stdout: str) -> list[dict[str, object]]:
    """R18-1: Extract PAIRED statistical comparison lines from stdout.

    Matches: PAIRED: <method> vs <baseline> [regime=<r>] mean_diff=<v> ...
    Returns a list of dicts with method, baseline, regime, and stats.
    """
    results: list[dict[str, object]] = []
    pattern = re.compile(
        rf"^PAIRED:\s+(\S+)\s+vs\s+(\S+)\s*(.*?)mean_diff=({_FLOAT_RE})"
        rf".*?std_diff=({_FLOAT_RE})"
        rf".*?t_stat=({_FLOAT_RE})"
        rf".*?p_value=({_FLOAT_RE})"
    )
    for line in stdout.splitlines():
        m = pattern.match(line.strip())
        if m:
            method, baseline, tags, mean_diff, std_diff, t_stat, p_value = m.groups()
            entry: dict[str, object] = {
                "method": method,
                "baseline": baseline,
                "mean_diff": float(mean_diff),
                "std_diff": float(std_diff),
                "t_stat": float(t_stat),
                "p_value": float(p_value),
            }
            # Extract regime if present
            regime_m = re.search(r"regime=(\S+)", tags)
            if regime_m:
                entry["regime"] = regime_m.group(1)
            # Extract CI if present
            ci_m = re.search(r"ci95=\(([^,]+),([^)]+)\)", line)
            if ci_m:
                entry["ci95_low"] = float(ci_m.group(1))
                entry["ci95_high"] = float(ci_m.group(2))
            results.append(entry)
    return results


def detect_nan_divergence(stdout: str, stderr: str) -> str | None:
    """Check stdout/stderr for NaN/Inf/divergence indicators.

    Returns a description of the issue if detected, None otherwise.
    """
    issues: list[str] = []
    combined = (stdout or "") + "\n" + (stderr or "")
    lower = combined.lower()

    # Check for NaN indicators
    if "nan" in lower:
        for pattern in ("loss: nan", "nan loss", "math domain error", "loss is nan"):
            if pattern in lower:
                issues.append(f"NaN detected: '{pattern}' found in output")
                break
        else:
            # Generic NaN mention — could be a false positive but worth flagging
            if re.search(r"\bnan\b", lower):
                issues.append("Possible NaN detected in output")

    # Check for Inf indicators. Negative lookahead excludes "info", "infolog", etc.
    if re.search(r"\binf(?!o\b)\b", lower):
        issues.append("Possible Inf value detected in output")

    # Check for divergence (loss > 100 is a common fast-fail threshold)
    for line in stdout.splitlines():
        match = _METRIC_PATTERN.match(line.strip())
        if match:
            name, value = match.groups()
            try:
                val = float(value)
                if math.isnan(val) or math.isinf(val):
                    issues.append(f"Non-finite metric: {name}={value}")
                elif "loss" in name.lower() and val > 100:
                    issues.append(f"Diverging loss: {name}={val} (>100)")
            except ValueError:
                pass

    return "; ".join(issues) if issues else None


@dataclass(frozen=True)
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    elapsed_sec: float
    metrics: dict[str, object]
    timed_out: bool = False
    # S-6 (tasks/hardening_plan_2026-08-13.md): set when this result is a
    # security-policy rejection (check_code_security / validate_requirements),
    # not an experiment crash. `returncode == -1` alone is indistinguishable
    # from a real experiment failure — callers should branch on this field
    # first, e.g. to skip a repair/refine loop that can't fix a policy
    # refusal by regenerating code. `stderr` still carries the human-readable
    # reason; this is just the typed signal that it's a rejection.
    rejected_reason: str | None = None


class SandboxProtocol(Protocol):
    """Structural type for sandbox backends (ExperimentSandbox, DockerSandbox)."""

    def run(self, code: str, *, timeout_sec: int = 300) -> SandboxResult: ...

    def run_project(
        self,
        project_dir: Path,
        *,
        entry_point: str = "main.py",
        timeout_sec: int = 300,
    ) -> SandboxResult: ...


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False
        )
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.kill()


def _run_with_timeout(
    command: list[str], *, timeout_sec: int, cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` that also stops the experiment's worker processes.

    ``subprocess.run`` kills only the direct child on timeout. Workers (joblib,
    DataLoader) keep running, and on Windows it then waits for them, because
    they hold the output pipes.
    """
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=env,
        start_new_session=True,  # POSIX: gives killpg a group of its own
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        stdout, stderr = proc.communicate(timeout=30)
        raise subprocess.TimeoutExpired(command, timeout_sec, stdout, stderr) from None
    except BaseException:
        _kill_process_tree(proc)
        raise
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def inject_harness(target_dir: Path) -> None:
    """Copy the immutable experiment harness into the target directory."""
    harness_src = Path(__file__).parent / "harness_template.py"
    if harness_src.exists():
        dest = target_dir / "experiment_harness.py"
        dest.write_text(harness_src.read_text(encoding="utf-8"), encoding="utf-8")
        logger.debug("Injected experiment harness into %s", target_dir)
    else:
        logger.warning("Harness template not found at %s", harness_src)


class ExperimentSandbox:
    def __init__(self, config: SandboxConfig, workdir: Path) -> None:
        self.config: SandboxConfig = config
        self.workdir: Path = workdir.resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self._run_counter: int = 0
        # Both run() and run_project() increment this counter; protect against
        # concurrent callers sharing one sandbox instance.
        self._counter_lock: threading.Lock = threading.Lock()

    def run(self, code: str, *, timeout_sec: int = 300) -> SandboxResult:
        security_err = check_code_security(
            code,
            label="experiment code",
            import_policy=self.config.import_policy,
            extra_allowed_imports=frozenset(self.config.allowed_imports),
        )
        if security_err:
            logger.error("Sandbox rejected code: %s", security_err)
            return SandboxResult(
                returncode=-1,
                stdout="",
                stderr=security_err,
                elapsed_sec=0.0,
                metrics={},
                rejected_reason=security_err,
            )

        script_path = self._next_script_path()
        self._write_script(script_path, code)

        start = time.monotonic()
        command = self._build_command(script_path)
        logger.debug("Running sandbox command: %s", command)

        result: SandboxResult
        try:
            env = safe_subprocess_env()
            completed = _run_with_timeout(
                command, timeout_sec=timeout_sec, cwd=self.workdir, env=env
            )
            result = self._result_from_completed(completed, elapsed_sec=time.monotonic() - start)
        except subprocess.TimeoutExpired as exc:
            result = self._result_from_timeout(
                exc, timeout_sec=timeout_sec, elapsed_sec=time.monotonic() - start
            )
        except Exception as exc:  # noqa: BLE001
            result = self._result_from_exception(exc, elapsed_sec=time.monotonic() - start)

        if self._should_cleanup(result):
            self._cleanup_script(script_path)

        return result

    def run_project(
        self,
        project_dir: Path,
        *,
        entry_point: str = "main.py",
        timeout_sec: int = 300,
    ) -> SandboxResult:
        """Run a multi-file experiment project in the sandbox.

        Copies all ``.py`` files from *project_dir* into the sandbox work
        directory and executes *entry_point*. A project with a ``main.jl`` is Julia
        and starts from that file.
        """
        import shutil

        is_julia = (project_dir / julia.JULIA_MAIN).is_file()
        if is_julia:
            entry_point = julia.JULIA_MAIN

        with self._counter_lock:
            self._run_counter += 1
            counter = self._run_counter
        sandbox_project = self.workdir / f"_project_{counter}"
        if sandbox_project.exists():
            shutil.rmtree(sandbox_project)
        sandbox_project.mkdir(parents=True, exist_ok=True)

        # Pre-copy syntax validation — fail fast before any I/O
        err = validate_entry_point(entry_point)
        if err:
            return SandboxResult(
                returncode=-1,
                stdout="",
                stderr=err,
                elapsed_sec=0.0,
                metrics={},
            )

        rejection = _scan_project_inputs(
            project_dir,
            import_policy=self.config.import_policy,
            extra_allowed_imports=frozenset(self.config.allowed_imports),
        )
        if is_julia and not rejection:
            rejection = julia.rejection(
                project_dir,
                import_policy=self.config.import_policy,
                packages=self.config.julia_packages,
            )
        if rejection:
            logger.error("Sandbox rejected project: %s", rejection)
            return SandboxResult(
                returncode=-1,
                stdout="",
                stderr=rejection,
                elapsed_sec=0.0,
                metrics={},
                rejected_reason=rejection,
            )

        # R5-4: Inject immutable experiment harness before copying project files
        inject_harness(sandbox_project)

        # Copy all project files (will NOT overwrite harness — harness name is unique)
        for src_file in project_dir.iterdir():
            if src_file.is_file():
                dest = sandbox_project / src_file.name
                # Do not allow project to overwrite the harness
                if dest.name == "experiment_harness.py":
                    logger.warning("Project contains experiment_harness.py — skipping (immutable)")
                    continue
                dest.write_bytes(src_file.read_bytes())
            elif src_file.is_dir() and not src_file.name.startswith("."):
                import shutil as _shutil_proj

                dest_dir = sandbox_project / src_file.name
                _shutil_proj.copytree(src_file, dest_dir, dirs_exist_ok=True)

        if is_julia:
            julia.install_device(sandbox_project)

        # Post-copy resolve check — catches symlink-based escapes
        err = validate_entry_point_resolved(sandbox_project, entry_point)
        if err:
            return SandboxResult(
                returncode=-1,
                stdout="",
                stderr=err,
                elapsed_sec=0.0,
                metrics={},
            )

        entry = sandbox_project / entry_point
        if not entry.exists():
            return SandboxResult(
                returncode=-1,
                stdout="",
                stderr=f"Entry point {entry_point} not found in project",
                elapsed_sec=0.0,
                metrics={},
            )

        start = time.monotonic()
        problem = julia.known_result_problem(sandbox_project, self.config) if is_julia else None
        if problem:
            # An ordinary failure, not a rejection: the repair loops can fix it.
            logger.error("Experiment not started: %s", problem)
            return SandboxResult(
                returncode=1,
                stdout="",
                stderr=problem,
                elapsed_sec=time.monotonic() - start,
                metrics={},
            )

        start = time.monotonic()
        command = julia.command(entry) if is_julia else self._build_command(entry)
        logger.debug("Running project sandbox command: %s (cwd=%s)", command, sandbox_project)

        result: SandboxResult
        try:
            env = safe_subprocess_env()
            completed = _run_with_timeout(
                command, timeout_sec=timeout_sec, cwd=sandbox_project, env=env
            )
            result = self._result_from_completed(completed, elapsed_sec=time.monotonic() - start)
        except subprocess.TimeoutExpired as exc:
            result = self._result_from_timeout(
                exc, timeout_sec=timeout_sec, elapsed_sec=time.monotonic() - start
            )
        except Exception as exc:  # noqa: BLE001
            result = self._result_from_exception(exc, elapsed_sec=time.monotonic() - start)

        return result

    def _next_script_path(self) -> Path:
        with self._counter_lock:
            self._run_counter += 1
            counter = self._run_counter
        return self.workdir / f"_experiment_{counter}.py"

    @staticmethod
    def _write_script(script_path: Path, code: str) -> None:
        _ = script_path.write_text(code, encoding="utf-8")

    def _build_command(self, script_path: Path) -> list[str]:
        # Convert relative python_path to absolute WITHOUT resolving symlinks.
        # Using .resolve() would follow venv symlinks to the system Python binary,
        # which loses the venv context (site-packages like numpy become unavailable).
        python = self.config.python_path
        python_path = Path(python)
        if not python_path.is_absolute():
            # A bare command (e.g. "python", "python3", no path separator) is
            # meant to be resolved via PATH, not joined onto cwd — cwd-joining
            # it produces a nonexistent file like "<cwd>/python".
            if os.sep not in python and (not os.altsep or os.altsep not in python):
                resolved = shutil.which(python)
                python_path = Path(resolved) if resolved else python_path
            else:
                python_path = Path.cwd() / python_path
        # -u: unbuffered stdout/stderr so subprocess.run captures all output
        return [str(python_path), "-u", str(script_path)]

    @staticmethod
    def _result_from_completed(
        completed: subprocess.CompletedProcess[str], *, elapsed_sec: float
    ) -> SandboxResult:
        metrics = parse_metrics(completed.stdout)
        return SandboxResult(
            returncode=completed.returncode,
            stdout=completed.stdout,
            stderr=completed.stderr,
            elapsed_sec=elapsed_sec,
            metrics=dict(metrics.items()),
        )

    @staticmethod
    def _result_from_timeout(
        exc: subprocess.TimeoutExpired,
        *,
        timeout_sec: int,
        elapsed_sec: float,
    ) -> SandboxResult:
        # _run_with_timeout() has already killed the experiment and its workers.
        stdout = _to_text(exc.stdout)
        stderr = _to_text(exc.stderr)
        metrics = parse_metrics(stdout)
        logger.warning("Sandbox execution timed out after %ss", timeout_sec)
        return SandboxResult(
            returncode=-1,
            stdout=stdout,
            stderr=stderr,
            elapsed_sec=elapsed_sec,
            metrics=dict(metrics.items()),
            timed_out=True,
        )

    @staticmethod
    def _result_from_exception(exc: Exception, *, elapsed_sec: float) -> SandboxResult:
        logger.exception("Sandbox execution failed: %s", exc)
        return SandboxResult(
            returncode=-1,
            stdout="",
            stderr=str(exc),
            elapsed_sec=elapsed_sec,
            metrics={},
        )

    @staticmethod
    def _should_cleanup(result: SandboxResult) -> bool:
        return result.returncode == 0 and not result.timed_out

    @staticmethod
    def _cleanup_script(script_path: Path) -> None:
        try:
            script_path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            logger.warning("Failed to delete temporary file: %s", script_path)
