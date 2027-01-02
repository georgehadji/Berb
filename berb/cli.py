"""Berb CLI — run the 23-stage autonomous research pipeline."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from berb.adapters import create_adapters
from berb.commands import (
    cmd_analyze_results,
    cmd_anti_ai_editing,
    cmd_obsidian_init,
    cmd_rebuttal_enhanced,
    cmd_run_orchestrator,
    cmd_run_reasoner,
    setup_claude_scholar_commands,
)
from berb.config import (
    CONFIG_SEARCH_ORDER,
    EXAMPLE_CONFIG,
    RCConfig,
    resolve_config_path,
    validate_server_bind,
)
from berb.health import print_doctor_report, run_doctor, write_doctor_report

if TYPE_CHECKING:
    from berb.literature.models import Paper
    from berb.trends.topic_finder import Topic
    from berb.trends.topic_ranking import RankingReport

try:
    from dotenv import load_dotenv

    # override=True: .env is authoritative over stale shell/OS env vars
    load_dotenv(override=True)
except ImportError:
    pass

# Pipeline output contains non-ASCII characters (arrows, em-dashes, etc.).
# When stdout/stderr is redirected (piped, tee'd, logged to a file) instead
# of a real console, Python falls back to the system codepage with strict
# error handling instead of the console's lenient one — crashing the whole
# run on a single print(). Force UTF-8 with replacement so redirected runs
# can't die on encoding.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# ---------------------------------------------------------------------------
# OpenCode installation helpers
# ---------------------------------------------------------------------------


def _is_opencode_installed() -> bool:
    """Check if the ``opencode`` CLI is available on PATH."""
    opencode_cmd = shutil.which("opencode")
    if opencode_cmd is None:
        return False
    try:
        r = subprocess.run(
            [opencode_cmd, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _is_npm_installed() -> bool:
    """Check if ``npm`` is available on PATH."""
    return shutil.which("npm") is not None


def _install_opencode() -> bool:
    """Install OpenCode globally via npm.  Returns True on success."""
    print("  Installing opencode-ai (this may take a minute)...")
    npm_cmd = shutil.which("npm")
    if not npm_cmd:
        print("  npm is not installed. Cannot install OpenCode.")
        return False
    try:
        r = subprocess.run(
            [npm_cmd, "i", "-g", "opencode-ai@latest"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
        if r.returncode == 0:
            print("  OpenCode installed successfully!")
            return True
        else:
            print(f"  Installation failed (exit {r.returncode}):")
            if r.stderr:
                for line in r.stderr.strip().splitlines()[:5]:
                    print(f"    {line}")
            return False
    except subprocess.TimeoutExpired:
        print("  Installation timed out.")
        return False
    except Exception as exc:  # noqa: BLE001
        print(f"  Installation failed: {exc}")
        return False


def _prompt_opencode_install() -> bool:
    """Interactively prompt the user to install OpenCode.

    Returns True if OpenCode is now available (already installed or
    just installed successfully).  Returns False otherwise.
    """
    if _is_opencode_installed():
        return True

    if not sys.stdin.isatty():
        return False

    print()
    print("=" * 60)
    print("  OpenCode Beast Mode  (Recommended)")
    print("=" * 60)
    print()
    print("  OpenCode is an AI coding agent that dramatically improves")
    print("  experiment code generation for complex research tasks.")
    print()
    print("  With OpenCode enabled, Berb can generate multi-file")
    print("  experiment projects with custom architectures, training")
    print("  loops, and ablation studies — far beyond single-file limits.")
    print()

    if not _is_npm_installed():
        print("  Node.js/npm is required but not installed.")
        print("  To install OpenCode later:")
        print("    1. Install Node.js: https://nodejs.org/")
        print("    2. Run: npm i -g opencode-ai@latest")
        print("    — or: berb setup")
        print()
        return False

    try:
        answer = input("  Install OpenCode now? [Y/n]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False

    if answer in ("", "y", "yes"):
        success = _install_opencode()
        if not success:
            print("  You can retry later with: berb setup")
        return success
    else:
        print("  Skipped. You can install later with: berb setup")
        return False


def _resolve_config_or_exit(args: argparse.Namespace) -> Path | None:
    """Resolve config path from args, printing helpful errors on failure.

    Returns the resolved Path on success, or None if the config cannot be found
    (after printing an error message to stderr).
    """
    path = resolve_config_path(getattr(args, "config", None))
    if path is not None and not path.exists():
        print(f"Error: config file not found: {path}", file=sys.stderr)
        return None
    if path is None:
        search_list = ", ".join(CONFIG_SEARCH_ORDER)
        print(
            f"Error: no config file found (searched: {search_list}).\n"
            f"Run 'berb init' to create one from the example template.",
            file=sys.stderr,
        )
        return None
    return path


# ---------------------------------------------------------------------------
# Upload argument resolution
# ---------------------------------------------------------------------------


def _resolve_upload_args(args: argparse.Namespace) -> list[Path]:
    """Resolve ``--upload`` and ``--upload-dir`` CLI args to existing file paths.

    Skips missing files and non-PDF files, which the pipeline cannot ingest.
    """
    uploaded: list[Path] = []
    raw_paths: list[str] = []

    raw_paths.extend(getattr(args, "upload", []) or [])
    upload_dir = getattr(args, "upload_dir", None)
    if upload_dir:
        d = Path(upload_dir)
        if d.is_dir():
            raw_paths.extend(str(p.resolve()) for p in d.iterdir() if p.is_file())
        else:
            print(f"Warning: --upload-dir not found: {upload_dir}", file=sys.stderr)

    for p in raw_paths:
        resolved = Path(p).resolve()
        if not resolved.exists():
            print(f"Warning: uploaded file not found, skipping: {p}", file=sys.stderr)
        elif resolved.suffix.lower() != ".pdf":
            print(f"Warning: only PDF files can be included, skipping: {p}", file=sys.stderr)
        else:
            uploaded.append(resolved)

    return uploaded


def _generate_run_id(topic: str) -> str:
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    topic_hash = hashlib.sha256(topic.encode()).hexdigest()[:6]
    return f"rc-{ts}-{topic_hash}"


def cmd_run(args: argparse.Namespace) -> int:
    resolved = _resolve_config_or_exit(args)
    if resolved is None:
        return 1
    config_path = resolved
    topic = cast(str | None, args.topic)
    output = cast(str | None, args.output)
    from_stage_name = cast(str | None, args.from_stage)
    auto_approve = cast(bool, args.auto_approve)
    skip_preflight = cast(bool, args.skip_preflight)
    resume = cast(bool, args.resume)
    skip_noncritical = cast(bool, args.skip_noncritical_stage)
    no_graceful_degradation = cast(bool, args.no_graceful_degradation)

    kb_root_path = None
    config = RCConfig.load(config_path, check_paths=False)

    # Override graceful_degradation if CLI flag is set
    if no_graceful_degradation:
        import dataclasses as _dc_gd

        new_research = _dc_gd.replace(config.research, graceful_degradation=False)
        config = _dc_gd.replace(config, research=new_research)

    # Derive gate behavior from project.mode (CLI --auto-approve overrides)
    from berb.pipeline.runner import gate_policy

    # --auto-approve is a store_true flag: False means "not given".
    auto_approve, stop_on_gate = gate_policy(config.project.mode, auto_approve or None)

    if topic:
        import dataclasses

        new_research = dataclasses.replace(config.research, topic=topic)
        config = dataclasses.replace(config, research=new_research)

    max_cost = cast(float | None, getattr(args, "max_cost", None))
    if max_cost is not None:
        import dataclasses

        if max_cost <= 0:
            print("Error: --max-cost must be above 0", file=sys.stderr)
            return 1
        config = dataclasses.replace(
            config, llm=dataclasses.replace(config.llm, max_cost_usd=max_cost)
        )

    # Resolve uploaded files
    uploaded = _resolve_upload_args(args)
    if uploaded:
        import dataclasses as _dc_ul

        new_research = _dc_ul.replace(
            config.research, uploaded_file_paths=tuple(str(p) for p in uploaded)
        )
        config = _dc_ul.replace(config, research=new_research)
        print(f"Including {len(uploaded)} uploaded file(s) in pipeline.")

    # --- LLM Preflight ---
    if not skip_preflight:
        from berb.llm import create_llm_client

        client = create_llm_client(config)
        print("Preflight check...", end=" ", flush=True)
        ok, msg = client.preflight()
        if ok:
            print(msg)
        else:
            print(f"FAILED — {msg}", file=sys.stderr)
            return 1

    run_id = _generate_run_id(config.research.topic)
    run_dir = Path(output or f"artifacts/{run_id}")

    # BUG-119: When --resume without --output, search for the most recent
    # existing run directory that matches the topic and has a checkpoint.
    #
    # Matching must not hash config.research.topic — that's just the static
    # config default and can silently diverge from whatever topic the
    # original run was started with (e.g. via a one-off --topic override
    # that was never saved back into config.yaml). Match each candidate
    # against its own persisted topic.txt instead, falling back to the
    # dirname hash only for older runs saved before topic.txt existed.
    if resume and not output:
        explicit_topic_hash = hashlib.sha256(topic.encode()).hexdigest()[:6] if topic else None
        artifacts_root = Path("artifacts")
        if artifacts_root.is_dir():

            def _is_candidate(d: Path) -> bool:
                if not (
                    d.is_dir() and d.name.startswith("rc-") and (d / "checkpoint.json").exists()
                ):
                    return False
                if explicit_topic_hash is None:
                    # No --topic re-supplied this invocation: resume intent
                    # is "whatever I was last doing", not tied to any topic.
                    return True
                topic_file = d / "topic.txt"
                if topic_file.exists():
                    persisted = topic_file.read_text(encoding="utf-8").strip()
                    return persisted == topic
                return d.name.endswith(f"-{explicit_topic_hash}")

            candidates = sorted(
                (d for d in artifacts_root.iterdir() if _is_candidate(d)),
                key=lambda d: d.name,
                reverse=True,  # newest first (timestamp in name)
            )
            if candidates:
                run_dir = candidates[0]
                run_id = run_dir.name
                print(f"Found existing run to resume: {run_dir}")
            else:
                match_desc = f"topic '{topic}'" if topic else "any topic"
                print(
                    f"Warning: --resume specified but no checkpoint found "
                    f"for {match_desc}. Starting new run.",
                    file=sys.stderr,
                )

    run_dir.mkdir(parents=True, exist_ok=True)

    # Resuming re-reads config.research.topic — the static config default
    # unless --topic is re-supplied — which can silently diverge from the
    # topic this specific run's earlier stages actually used. Restore the
    # topic that was persisted at the run's first execution instead.
    if resume:
        topic_file = run_dir / "topic.txt"
        if topic_file.exists():
            persisted_topic = topic_file.read_text(encoding="utf-8").strip()
            if persisted_topic and persisted_topic != config.research.topic:
                print(
                    f"Resuming with topic recorded at run start "
                    f"(overriding config default): {persisted_topic[:80]}..."
                )
                import dataclasses as _dc_topic

                new_research = _dc_topic.replace(config.research, topic=persisted_topic)
                config = _dc_topic.replace(config, research=new_research)

    if config.knowledge_base.root:
        kb_root_path = Path(config.knowledge_base.root)
        kb_root_path.mkdir(parents=True, exist_ok=True)

    adapters = create_adapters(config)

    from berb.pipeline.checkpoint import load_checkpoint
    from berb.pipeline.runner import execute_pipeline
    from berb.pipeline.stages import Stage

    # --- Determine start stage ---
    from_stage = Stage.TOPIC_INIT
    if from_stage_name:
        try:
            from_stage = Stage[from_stage_name.upper()]
        except KeyError:
            valid = ", ".join(s.name for s in Stage)
            print(
                f"Error: unknown stage '{from_stage_name}'. Valid stages: {valid}",
                file=sys.stderr,
            )
            return 1
        from berb.pipeline.iterative import supersede_from_stage

        moved_to = supersede_from_stage(run_dir, from_stage)
        if moved_to is not None:
            print(f"Moved earlier outputs of stage {int(from_stage)} onward to {moved_to}")
    elif resume:
        state = load_checkpoint(run_dir)
        if state is not None and state.complete:
            # PC-6: a finished run used to read as "no checkpoint" and restart
            # at stage 1 in the same directory, overwriting the paper.
            print(f"Run {run_id} is already complete; nothing to resume.")
            print("  Use --from-stage to re-run part of it.")
            return 0
        if state is not None and state.unreadable:
            print(
                f"Warning: checkpoint in {run_dir} is unreadable; starting from stage 1.",
                file=sys.stderr,
            )
        elif state is not None and state.next_stage is not None:
            from_stage = state.next_stage
            print(f"Resuming from checkpoint: Stage {int(from_stage)}: {from_stage.name}")

    if not skip_preflight and from_stage <= Stage.ITERATIVE_REFINE:
        from berb.domains.detector import detect_domain
        from berb.experiment import julia

        # Stage 10 would stop on this too, but only after the earlier stages are paid for.
        is_julia = detect_domain(topic=config.research.topic).entry_point == julia.JULIA_MAIN
        problem = julia.unavailable(config.experiment) if is_julia else None
        if problem:
            print(f"Error: {problem}", file=sys.stderr)
            return 1

    from berb import __version__

    print(f"Berb v{__version__} — Starting pipeline")
    print(f"  Run ID:  {run_id}")
    print(f"  Topic:   {config.research.topic}")
    print(f"  Output:  {run_dir}")
    print(f"  Mode:    {config.project.mode}")
    print(f"  From:    Stage {int(from_stage)}: {from_stage.name}")

    # Hint: OpenCode beast mode
    exp_cfg = getattr(config, "experiment", None)
    oc_cfg = getattr(exp_cfg, "opencode", None)
    if oc_cfg and getattr(oc_cfg, "enabled", False) and not _is_opencode_installed():
        print()
        print("  Hint: OpenCode beast mode is enabled but not installed.")
        print("        Run 'berb setup' to install for better code generation.")

    print()

    import asyncio as _asyncio

    results = _asyncio.run(
        execute_pipeline(
            run_dir=run_dir,
            run_id=run_id,
            config=config,
            adapters=adapters,
            from_stage=from_stage,
            auto_approve_gates=auto_approve,
            stop_on_gate=stop_on_gate,
            skip_noncritical=skip_noncritical,
            kb_root=kb_root_path,
            reset_cost_tracker=True,
        )
    )

    done = sum(1 for r in results if r.status.value == "done")
    failed = sum(1 for r in results if r.status.value == "failed")
    print(f"\nPipeline complete: {done}/{len(results)} stages done, {failed} failed")
    return 0 if failed == 0 else 1


def cmd_validate(args: argparse.Namespace) -> int:
    import yaml

    from berb.config import validate_config

    resolved = _resolve_config_or_exit(args)
    if resolved is None:
        return 1
    config_path = resolved
    no_check_paths = cast(bool, args.no_check_paths)

    with config_path.open(encoding="utf-8") as f:
        loaded = cast(object, yaml.safe_load(f))

    if loaded is None:
        data: dict[str, object] = {}
    elif isinstance(loaded, dict):
        loaded_map = cast(Mapping[object, object], loaded)
        data = {str(key): value for key, value in loaded_map.items()}
    else:
        print("Config validation FAILED:")
        print("  Error: Config root must be a mapping")
        return 1

    result = validate_config(data, check_paths=not no_check_paths)
    if result.ok:
        print("Config validation passed")
        for w in result.warnings:
            print(f"  Warning: {w}")
        return 0
    else:
        print("Config validation FAILED:")
        for e in result.errors:
            print(f"  Error: {e}")
        return 1


def cmd_doctor(args: argparse.Namespace) -> int:
    resolved = _resolve_config_or_exit(args)
    if resolved is None:
        return 1
    config_path = resolved
    output = cast(str | None, args.output)

    report = run_doctor(config_path)
    print_doctor_report(report)
    if output:
        write_doctor_report(report, Path(output))
    return 0 if report.overall == "pass" else 1


def cmd_project(args: argparse.Namespace) -> int:
    """C1: Multi-project management commands."""
    from berb.project.manager import ProjectManager

    action = cast(str, args.project_action)
    config_path = Path(cast(str, args.config))
    config = RCConfig.load(config_path, check_paths=False)
    pm = ProjectManager(Path(config.multi_project.projects_dir))

    if action == "list":
        projects = pm.list_all()
        if not projects:
            print("No projects found.")
        for p in projects:
            marker = " *" if pm.active and pm.active.name == p.name else ""
            print(f"  {p.name} [{p.status}]{marker}")
        return 0
    elif action == "status":
        status = pm.get_status()
        print(f"Total projects: {status['total']}")
        print(f"Active: {status.get('active', 'none')}")
        return 0
    elif action == "create":
        name = cast(str, args.name)
        topic = cast(str | None, getattr(args, "topic", None))
        proj = pm.create(name, str(config_path), topic=topic or "")
        print(f"Created project: {proj.name}")
        return 0
    elif action == "switch":
        name = cast(str, args.name)
        pm.switch(name)
        print(f"Switched to project: {name}")
        return 0
    elif action == "compare":
        names = cast(list[str], args.names)
        if len(names) != 2:
            print("Error: compare requires exactly 2 project names", file=sys.stderr)
            return 1
        result = pm.compare(names[0], names[1])
        print(f"Comparing {names[0]} vs {names[1]}:")
        for k, v in result.get("metric_diff", {}).items():
            print(f"  {k}: delta={v['delta']:.4f}")
        return 0
    else:
        print(f"Unknown project action: {action}", file=sys.stderr)
        return 1


def cmd_mcp(args: argparse.Namespace) -> int:
    """C3: MCP integration commands."""
    start = cast(bool, args.start)
    if start:
        print("The MCP server has no transport yet, so it cannot be started.", file=sys.stderr)
        return 1
    else:
        from berb.mcp.tools import list_tool_names

        names = list_tool_names()
        print("Available MCP tools:")
        for name in names:
            print(f"  {name}")
        return 0


def cmd_overleaf(args: argparse.Namespace) -> int:
    """C4: Overleaf sync commands."""
    config_path = Path(cast(str, args.config))
    config = RCConfig.load(config_path, check_paths=False)

    if not config.overleaf.enabled:
        print("Overleaf sync is not enabled in config.", file=sys.stderr)
        return 1

    from berb.overleaf.sync import OverleafSync

    sync = OverleafSync(
        git_url=config.overleaf.git_url,
        branch=config.overleaf.branch,
    )

    do_sync = cast(bool, args.sync)
    do_status = cast(bool, args.status)

    if do_status:
        status = sync.get_status()
        for k, v in status.items():
            print(f"  {k}: {v}")
        return 0
    elif do_sync:
        run_dir = Path(cast(str, args.run_dir))
        if not run_dir.exists():
            print(f"Error: run_dir not found: {run_dir}", file=sys.stderr)
            return 1
        sync.setup(run_dir)
        changed = sync.pull_changes()
        print(f"Pulled {len(changed)} changed file(s) from Overleaf. The paper was not uploaded.")
        return 0
    else:
        print("Use --sync or --status", file=sys.stderr)
        return 1


def cmd_serve(args: argparse.Namespace) -> int:
    """Start the FastAPI web server."""
    config_path = Path(cast(str, args.config))
    if not config_path.exists():
        print(f"Error: config file not found: {config_path}", file=sys.stderr)
        return 1

    config = RCConfig.load(config_path, check_paths=False)
    host = cast(str, args.host) or config.server.host
    port = int(cast(int, args.port) or config.server.port)

    bind_error = validate_server_bind(host, config.server.auth_token, config.server.insecure)
    if bind_error:
        print(f"Error: {bind_error}", file=sys.stderr)
        return 1

    try:
        import uvicorn

        from berb.server.app import create_app
    except ImportError as exc:
        print(
            f"Error: web dependencies not installed — pip install berb[web]\n{exc}",
            file=sys.stderr,
        )
        return 1

    app = create_app(config, monitor_dir=args.monitor_dir)
    uvicorn.run(app, host=host, port=port)
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    """Start dashboard-only server (no pipeline control)."""
    config_path = Path(cast(str, args.config))
    if not config_path.exists():
        print(f"Error: config file not found: {config_path}", file=sys.stderr)
        return 1

    config = RCConfig.load(config_path, check_paths=False)
    host = cast(str, args.host) or config.server.host
    port = int(cast(int, args.port) or config.server.port)

    bind_error = validate_server_bind(host, config.server.auth_token, config.server.insecure)
    if bind_error:
        print(f"Error: {bind_error}", file=sys.stderr)
        return 1

    try:
        import uvicorn

        from berb.server.app import create_app
    except ImportError as exc:
        print(
            f"Error: web dependencies not installed — pip install berb[web]\n{exc}",
            file=sys.stderr,
        )
        return 1

    app = create_app(config, dashboard_only=True, monitor_dir=args.monitor_dir)
    uvicorn.run(app, host=host, port=port)
    return 0


def cmd_wizard(args: argparse.Namespace) -> int:
    """Run the interactive setup wizard."""
    from berb.wizard.quickstart import QuickStartWizard

    wizard = QuickStartWizard()
    output = cast(str | None, args.output)

    import yaml

    config = wizard.run_interactive()
    if not config:
        # SF-27: a blank topic returns {}; writing it would wipe --output.
        print("Wizard cancelled; nothing written.", file=sys.stderr)
        return 1
    if output:
        Path(output).write_text(yaml.dump(config, default_flow_style=False))
        print(f"Config written to {output}")
    else:
        print(yaml.dump(config, default_flow_style=False))
    return 0


_PROVIDER_CHOICES = {
    "1": ("openai", "OPENAI_API_KEY"),
    "2": ("openrouter", "OPENROUTER_API_KEY"),
    "3": ("deepseek", "DEEPSEEK_API_KEY"),
    "4": ("minimax", "MINIMAX_API_KEY"),
    "5": ("acp", ""),
}

_PROVIDER_URLS = {
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "minimax": "https://api.minimax.io/v1",
}

_PROVIDER_MODELS = {
    "openai": ("gpt-4o", ["gpt-4.1", "gpt-4o-mini"]),
    "openrouter": (
        "openai/gpt-4o",
        [
            "openai/gpt-4.1",
            "anthropic/claude-sonnet-5.6",
            "openai/gpt-4o-mini",
        ],
    ),
    "deepseek": ("deepseek-v4-flash", ["deepseek-v4-pro"]),
    "minimax": ("MiniMax-M2.5", ["MiniMax-M2.5-highspeed"]),
}


def cmd_init(args: argparse.Namespace) -> int:
    force = cast(bool, args.force)
    dest = Path("config.arc.yaml")

    if dest.exists() and not force:
        print(f"{dest} already exists. Use --force to overwrite.", file=sys.stderr)
        return 1

    # Look for the example config: first in repo root (relative to package),
    # then in CWD (for development), then bundled in the package data dir.
    _candidates = [
        Path(__file__).resolve().parent.parent / EXAMPLE_CONFIG,  # repo root
        Path.cwd() / EXAMPLE_CONFIG,  # cwd fallback
        Path(__file__).resolve().parent / "data" / EXAMPLE_CONFIG,  # packaged
    ]
    example = next((p for p in _candidates if p.exists()), None)
    if example is None:
        print(
            f"Error: example config not found.\nSearched: {', '.join(str(c) for c in _candidates)}",
            file=sys.stderr,
        )
        return 1

    # Interactive provider prompt (TTY only, else default to openrouter)
    choice = "2"
    if sys.stdin.isatty():
        print("Select LLM provider:")
        print("  1) openai       (requires OPENAI_API_KEY)")
        print("  2) openrouter   (requires OPENROUTER_API_KEY)  [default]")
        print("  3) deepseek     (requires DEEPSEEK_API_KEY)")
        print("  4) minimax      (requires MINIMAX_API_KEY)")
        print("  5) acp          (local AI agent — no API key needed)")
        try:
            raw = input("Choice [2]: ").strip()
        except (EOFError, KeyboardInterrupt):
            raw = ""
        if raw in _PROVIDER_CHOICES:
            choice = raw

    provider, api_key_env = _PROVIDER_CHOICES[choice]

    content = example.read_text(encoding="utf-8")

    # String-based replacement to preserve YAML comments.
    # NOTE: these placeholders must match configs/config.arc.example.yaml's
    # actual defaults (provider: "openrouter", not "openai-compatible") —
    # a prior mismatch here silently no-op'd the entire customization step.
    content = content.replace('provider: "openrouter"', f'provider: "{provider}"')

    if provider == "acp":
        # ACP doesn't need base_url or api_key
        content = content.replace('base_url: "https://openrouter.ai/api/v1"', 'base_url: ""')
        content = content.replace('api_key_env: "OPENROUTER_API_KEY"', 'api_key_env: ""')
    else:
        base_url = _PROVIDER_URLS.get(provider, "https://openrouter.ai/api/v1")
        content = content.replace(
            'base_url: "https://openrouter.ai/api/v1"', f'base_url: "{base_url}"'
        )
        if api_key_env:
            content = content.replace(
                'api_key_env: "OPENROUTER_API_KEY"', f'api_key_env: "{api_key_env}"'
            )

    if provider in _PROVIDER_MODELS:
        primary, fallbacks = _PROVIDER_MODELS[provider]
        content = content.replace('primary_model: "openai/gpt-4o"', f'primary_model: "{primary}"')
        # Replace fallback models block
        # NOTE: must match configs/config.arc.example.yaml's actual fallback
        # block, otherwise this replace() silently no-ops.
        old_fallbacks = (
            "  fallback_models:\n"
            '    - "openai/gpt-4.1"\n'
            '    - "anthropic/claude-sonnet-5.6"\n'
            '    - "openai/gpt-4o-mini"'
        )
        new_fallbacks = "  fallback_models:\n" + "".join(f'    - "{m}"\n' for m in fallbacks)
        content = content.replace(old_fallbacks, new_fallbacks.rstrip("\n"))

    dest.write_text(content, encoding="utf-8")
    print(f"Created {dest} (provider: {provider})")

    if provider == "acp":
        print("\nNext steps:")
        print("  1. Ensure your ACP agent is installed and on PATH")
        print("  2. Edit config.arc.yaml to set llm.acp.agent if needed")
        print("  3. Run: berb doctor")
    else:
        env_var = api_key_env or "OPENAI_API_KEY"
        print("\nNext steps:")
        print(f"  1. Export your API key: export {env_var}=sk-...")
        print("  2. Edit config.arc.yaml to customize your settings")
        print("  3. Run: berb doctor")

    # Offer OpenCode installation
    _prompt_opencode_install()

    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    """Post-install setup — check and install optional tools."""
    print("Berb — Environment Setup\n")

    # 1. OpenCode
    if _is_opencode_installed():
        try:
            opencode_cmd = shutil.which("opencode") or "opencode"
            r = subprocess.run(
                [opencode_cmd, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
            ver = r.stdout.strip() or "unknown"
        except Exception:  # noqa: BLE001
            ver = "unknown"
        print(f"  [OK] OpenCode is installed (version: {ver})")
    else:
        installed = _prompt_opencode_install()
        if installed:
            print("  [OK] OpenCode is now available")
        else:
            print("  [--] OpenCode not installed (beast mode will be unavailable)")

    # 2. Docker (informational)
    print()
    if shutil.which("docker"):
        print("  [OK] Docker is available (sandbox execution enabled)")
    else:
        print("  [--] Docker not found (experiment sandbox unavailable)")
        print("       Install: https://docs.docker.com/get-docker/")

    # 3. LaTeX (informational)
    if shutil.which("pdflatex"):
        print("  [OK] LaTeX is available (PDF paper compilation enabled)")
    else:
        print("  [--] LaTeX not found (paper will be exported as .tex only)")
        print("       Install: sudo apt install texlive-full  (or equivalent)")

    print()
    print("Run 'berb doctor' for a full environment health check.")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from berb.report import generate_report, write_report

    run_dir = Path(cast(str, args.run_dir))
    output = cast(str | None, args.output)

    try:
        report = generate_report(run_dir)
    except (FileNotFoundError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    print(report)
    if output:
        write_report(run_dir, Path(output))
        print(f"\nReport written to {output}")
    return 0


# ── Research Enhancement commands (Agent D) ───────────────────────


def _check_topics(
    config: RCConfig,
    topics: Sequence[Topic],
    ask: Callable[[str], str],
    year_min: int,
    until: int,
    top: int,
    llm_config: Any = None,
) -> RankingReport:
    """Check topics against published work and the journals of their field, and rank them.

    *llm_config* is the LLM client's own configuration, with the key that reranking needs.
    """
    from functools import partial

    from berb.literature.novelty import find_web_overlaps
    from berb.literature.openalex_client import search_openalex
    from berb.literature.search import search_papers_multi_query
    from berb.llm.rerank import try_rerank
    from berb.pipeline._domain import _detect_domain
    from berb.trends.topic_ranking import DYNAMICS_JOURNALS, rank_topics

    # A web search cannot be held to a cutoff year.
    web = config.perplexity.enabled and not until
    web_key = os.environ.get(config.perplexity.api_key_env, "") if web else ""

    def rank(claim: str, papers: list[Paper]) -> list[Paper]:
        order = try_rerank(llm_config, claim, [f"{p.title}. {p.abstract}"[:2000] for p in papers])
        return papers if order is None else [papers[i] for i in order]

    subject = " ".join(f"{t.title} {t.question}" for t in topics)
    return rank_topics(
        topics,
        ask=ask,
        search=lambda queries: search_papers_multi_query(
            queries,
            limit_per_query=15,
            year_max=until,
            s2_api_key=config.llm.s2_api_key,
            perplexity_top_up=web,
            perplexity_api_key=web_key,
            required_source="openalex",
        ),
        search_journals=partial(
            search_openalex, limit=30, year_min=year_min, year_max=until, raise_on_failure=True
        ),
        journals=DYNAMICS_JOURNALS if _detect_domain(subject)[0] == "dynamics" else (),
        rank=rank,
        web_check=partial(find_web_overlaps, api_key=web_key) if web else None,
        year_max=until,
        top=top,
    )


def _suggest_topics(config: RCConfig, domains: list[str], args: argparse.Namespace) -> int:
    """Propose research topics, and check and rank them. Calls a paid model."""
    from datetime import date

    from berb.literature.search import search_papers
    from berb.llm import create_llm_client
    from berb.llm.cost_tracker import get_cost_tracker
    from berb.llm.registry import resolve, routes_by_stage
    from berb.trends.topic_finder import find_topics

    until = cast(int, args.until_year)
    count, max_hours = cast(int, args.count), cast(float, args.max_hours)
    top = cast(int, args.top)
    if count < 1 or top < 1 or max_hours <= 0 or until < 0:
        print(
            "Error: --count, --top, --max-hours and --until-year must be positive", file=sys.stderr
        )
        return 1
    llm = create_llm_client(config)
    year_min = (until or date.today().year) - 2

    def asker(task: str) -> Callable[[str], str]:
        model = resolve(task, config) if routes_by_stage(config) else None

        def ask(prompt: str) -> str:
            messages = [{"role": "user", "content": prompt}]
            return llm.chat(messages, model=model, max_tokens=8192, json_mode=True).content

        return ask

    report = find_topics(
        domains,
        search=lambda field: search_papers(
            field,
            limit=40,
            year_min=year_min,
            year_max=until,
            s2_api_key=config.llm.s2_api_key,
        ),
        read=asker("literature"),
        propose=asker("reasoning"),
        count=count,
        max_hours=max_hours,
        year_max=until,
    )
    checked = None
    if report.topics and not args.no_check:
        checked = _check_topics(
            config,
            report.topics,
            asker("review"),
            year_min,
            until,
            top,
            getattr(llm, "config", None),
        )
    text = (checked or report).to_markdown()
    print(text)
    if args.output:
        out = Path(cast(str, args.output))
        out.mkdir(parents=True, exist_ok=True)
        (out / "topics.md").write_text(text, encoding="utf-8")
        (out / "topics.json").write_text(
            json.dumps((checked or report).to_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"Written to {out}")
    print(f"Model cost: ${get_cost_tracker().total_usd():.2f}")
    return 0 if (checked.ranked if checked else report.topics) else 1


def cmd_trends(args: argparse.Namespace) -> int:
    """Research trend tracking commands."""
    config_path = Path(cast(str, args.config))
    if not config_path.exists():
        print(f"Error: config file not found: {config_path}", file=sys.stderr)
        return 1

    config = RCConfig.load(config_path, check_paths=False)

    import asyncio

    from berb.trends.feeds import FeedManager
    from berb.trends.trend_analyzer import TrendAnalyzer

    domains = cast(list[str] | None, args.domains) or list(config.research.domains)
    if not domains:
        domains = ["machine learning"]

    feed_manager = FeedManager(
        sources=config.trends.sources,
        s2_api_key=config.llm.s2_api_key,
    )

    if cast(bool, args.digest):
        from berb.trends.daily_digest import DailyDigest

        digest = DailyDigest(feed_manager)
        result = asyncio.run(digest.generate(domains, config.trends.max_papers_per_day))
        print(result)
        return 0

    if cast(bool, args.analyze):
        papers = feed_manager.fetch_recent_papers(domains, max_papers=50)
        analyzer = TrendAnalyzer()
        analysis = analyzer.analyze(papers, config.trends.trend_window_days)
        print(analyzer.generate_trend_report(analysis))
        return 0

    if cast(bool, args.suggest_topics):
        return _suggest_topics(config, domains, args)

    print("Usage: berb trends --digest|--analyze|--suggest-topics")
    return 0


def cmd_calendar(args: argparse.Namespace) -> int:
    """Conference deadline calendar commands."""
    from berb.calendar.deadlines import ConferenceCalendar
    from berb.calendar.planner import SubmissionPlanner

    calendar = ConferenceCalendar.load_builtin()
    domains = cast(list[str] | None, args.domains)

    if cast(bool, args.upcoming):
        print(calendar.format_upcoming(domains=domains))
        return 0

    plan_venue = cast(str | None, args.plan)
    if plan_venue:
        planner = SubmissionPlanner(calendar)
        print(planner.format_plan(plan_venue))
        return 0

    print("Usage: berb calendar --upcoming|--plan <venue>")
    return 0


# ── New Workflow commands (Group A1) ───────────────────────────────


def cmd_literature(args: argparse.Namespace) -> int:
    """Run literature-only workflow (stages 1-8)."""
    import sys

    from berb import __version__
    from berb.config import load_config
    from berb.pipeline.runner import execute_pipeline
    from berb.pipeline.stages import Stage

    # Resolve config
    config_path = args.config or "config.berb.yaml"
    try:
        config = load_config(config_path)
    except Exception as e:
        print(f"Error loading config: {e}", file=sys.stderr)
        return 1

    import dataclasses

    # Override topic (the config is frozen: replace, don't assign — SF-13)
    config = dataclasses.replace(
        config, research=dataclasses.replace(config.research, topic=args.topic)
    )

    # Resolve uploaded files
    uploaded = _resolve_upload_args(args)
    if uploaded:
        new_research = dataclasses.replace(
            config.research,
            uploaded_file_paths=tuple(str(p) for p in uploaded),
        )
        config = dataclasses.replace(config, research=new_research)
        print(f"Including {len(uploaded)} uploaded file(s) in literature search.")

    # Generate run ID and directory
    run_id = _generate_run_id(config.research.topic)
    run_dir = Path(f"artifacts/{run_id}")
    run_dir.mkdir(parents=True, exist_ok=True)

    # Create adapters
    adapters = create_adapters(config)

    # Literature stages: 1-8
    from_stage = Stage.TOPIC_INIT

    print(f"Berb v{__version__} — Literature-only workflow")
    print(f"  Run ID:  {run_id}")
    print(f"  Topic:   {config.research.topic}")
    print(f"  Output:  {run_dir}")
    print("  Stages:  1-8 (TOPIC_INIT -> HYPOTHESIS_GEN)")
    print()

    # Execute pipeline
    import asyncio as _asyncio

    results = _asyncio.run(
        execute_pipeline(
            run_dir=run_dir,
            run_id=run_id,
            config=config,
            adapters=adapters,
            from_stage=from_stage,
            to_stage=Stage.HYPOTHESIS_GEN,
            auto_approve_gates=True,
            stop_on_gate=False,
            skip_noncritical=True,
            kb_root=None,
            reset_cost_tracker=True,
        )
    )

    done = sum(1 for r in results if r.status.value == "done")
    failed = sum(1 for r in results if r.status.value == "failed")
    print(f"\nLiterature workflow complete: {done}/{len(results)} stages done, {failed} failed")

    # Print output location
    print(f"\nResults saved to: {run_dir}")
    print("  - stage-01/: goal.md, hardware_profile.json")
    print("  - stage-02/: problem_tree.md")
    print("  - stage-03/: search_plan.yaml, sources.json, queries.json")
    print("  - stage-04/: candidates.jsonl, web_context.md, references.bib")
    print("  - stage-05/: shortlist.jsonl")
    print("  - stage-06/: cards/")
    print("  - stage-07/: synthesis.md")
    print("  - stage-08/: hypotheses.md, novelty_report.json, closest_work.md")

    return 0 if failed == 0 else 1


def _not_implemented(command: str, instead: str = "") -> int:
    """SF-13: these workflow commands used to print a plan and exit 0."""
    hint = f" Use `{instead}` instead." if instead else ""
    print(
        f"Error: `berb {command}` is not implemented yet; nothing was run.{hint}",
        file=sys.stderr,
    )
    return 2


def cmd_write(args: argparse.Namespace) -> int:
    """Write paper from existing results (not built yet)."""
    return _not_implemented("write", "berb run --from-stage RESULT_ANALYSIS")


def cmd_experiment(args: argparse.Namespace) -> int:
    """Run experiment-only workflow (not built yet)."""
    return _not_implemented("experiment", "berb run --from-stage EXPERIMENT_DESIGN")


def cmd_review(args: argparse.Namespace) -> int:
    """Review existing manuscript (not built yet)."""
    return _not_implemented("review")


def cmd_rebuttal(args: argparse.Namespace) -> int:
    """Generate rebuttal letter (not built yet)."""
    return _not_implemented("rebuttal")


def cmd_eval(args: argparse.Namespace) -> int:
    """Paper-vs-paper evaluation: ``eval citations`` and ``eval sxs``."""
    import json

    from berb.benchmarks import paper_quality as pq

    def _read(p: str) -> str | None:
        path = Path(p)
        if not path.is_file():
            print(f"Error: file not found: {p}", file=sys.stderr)
            return None
        return path.read_text(encoding="utf-8")

    if args.eval_command == "citations":
        gen, ref = _read(args.generated), _read(args.reference)
        if gen is None or ref is None:
            return 1
        p0 = {k.strip() for k in (args.p0 or "").split(",") if k.strip()}
        score = pq.citation_prf(pq.refs_from_bibtex(gen), pq.refs_from_bibtex(ref), p0)
        print(json.dumps(score.to_dict(), indent=2))
        return 0

    if args.eval_command == "sxs":
        if len(args.a) != len(args.b):
            print("Error: --a and --b need the same number of files", file=sys.stderr)
            return 1
        pairs = [(_read(a), _read(b)) for a, b in zip(args.a, args.b, strict=True)]
        if any(a is None or b is None for a, b in pairs):
            return 1
        if args.dry_run:
            print(f"Dry run: {len(pairs)} pair(s), {2 * len(pairs)} judge call(s). No LLM used.")
            return 0
        config_path = _resolve_config_or_exit(args)
        if config_path is None:
            return 1
        from berb.llm import create_llm_client

        config = RCConfig.load(config_path, check_paths=False)
        # With no --judge-model the client's primary (writer) model judges.
        if (args.judge_model or config.llm.primary_model) == config.llm.primary_model:
            print(
                "Warning: judge model equals the writer model; self-preference bias likely.",
                file=sys.stderr,
            )
        judge = pq.llm_judge(create_llm_client(config), model=args.judge_model)
        results: list[pq.SxSResult] = []
        rows: list[dict[str, object]] = []
        for i, (a, b) in enumerate(pairs):
            try:
                r = pq.sxs(a or "", b or "", judge=judge)
            except Exception as exc:  # noqa: BLE001 - one bad call must not lose the batch
                print(f"Warning: pair {i} failed: {exc}", file=sys.stderr)
                rows.append({"index": i, "error": str(exc)})
                continue
            results.append(r)
            rows.append({"index": i, **r.to_dict()})
        errors = len(pairs) - len(results)
        report = {
            "summary": pq.summarize(results).to_dict(),
            "errors": errors,
            "pairs": rows,
        }
        print(json.dumps(report, indent=2))
        if args.output:
            Path(args.output).write_text(json.dumps(report, indent=2), encoding="utf-8")
        return 1 if errors else 0

    print("Usage: berb eval {citations,sxs} ...", file=sys.stderr)
    return 1


def cmd_survey(args: argparse.Namespace) -> int:
    """Write a comprehensive literature review via Perplexity sonar-deep-research.

    This is deliberately a single API call, not a run through the 23-stage
    pipeline — sonar-deep-research already does autonomous multi-step
    search and produces a cited report directly.
    """

    from berb.config import load_config

    config_path = _resolve_config_or_exit(args)
    if config_path is None:
        return 1
    try:
        config = load_config(str(config_path))
    except Exception as e:
        print(f"Error loading config: {e}", file=sys.stderr)
        return 1

    if not config.perplexity.enabled:
        print(
            "Error: perplexity.enabled is false in config — 'berb survey' "
            "requires it (sonar-deep-research powers the review).",
            file=sys.stderr,
        )
        return 1

    api_key = os.environ.get(config.perplexity.api_key_env, "")
    if not api_key:
        print(
            f"Error: {config.perplexity.api_key_env} is not set. "
            "'berb survey' requires a Perplexity API key.",
            file=sys.stderr,
        )
        return 1

    print(f"Literature review: {args.topic}")
    print(
        "Note: sonar-deep-research is the most expensive Sonar tier "
        "(autonomous multi-step search + long-form report)."
    )
    if not args.yes:
        confirm = input("Continue? [y/N] ").strip().lower()
        if confirm not in ("y", "yes"):
            print("Aborted.")
            return 1

    from berb.llm.deep_query_client import DeepQueryClient

    client = DeepQueryClient(api_key=api_key)
    try:
        result = client.literature_review(topic=args.topic)
    except RuntimeError as e:
        print(f"Error: literature review failed: {e}", file=sys.stderr)
        return 1

    run_id = _generate_run_id(args.topic)
    output_path = Path(args.output) if args.output else Path(f"artifacts/survey-{run_id}.md")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    citations_md = ""
    if result.citations:
        citations_md = "\n\n## Sources\n\n" + "\n".join(
            f"- [{c.get('title') or c.get('url', '')}]({c.get('url', '')})"
            for c in result.citations
        )

    output_path.write_text(
        f"# Literature Review: {args.topic}\n\n{result.content}{citations_md}\n",
        encoding="utf-8",
    )

    print(f"\nDone — {len(result.citations)} sources cited.")
    print(f"Saved to: {output_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="berb",
        description="Berb — Autonomous Research Pipeline",
    )
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Run the 23-stage research pipeline")
    _ = run_p.add_argument("--topic", "-t", help="Override research topic")
    _ = run_p.add_argument(
        "--config",
        "-c",
        default=None,
        help="Config file (default: auto-detect config.arc.yaml or config.yaml)",
    )
    _ = run_p.add_argument("--output", "-o", help="Output directory")
    _ = run_p.add_argument("--from-stage", help="Start from a specific stage (e.g. PAPER_OUTLINE)")
    _ = run_p.add_argument("--auto-approve", action="store_true", help="Auto-approve gate stages")
    _ = run_p.add_argument("--skip-preflight", action="store_true", help="Skip LLM preflight check")
    _ = run_p.add_argument("--resume", action="store_true", help="Resume from last checkpoint")
    _ = run_p.add_argument(
        "--max-cost",
        type=float,
        help="Stop before the run spends more than this on models, in USD (resume with --resume)",
    )
    _ = run_p.add_argument(
        "--skip-noncritical-stage",
        action="store_true",
        help="Skip noncritical stages on failure instead of aborting",
    )
    _ = run_p.add_argument(
        "--no-graceful-degradation",
        action="store_true",
        help="Disable graceful degradation: fail pipeline on quality gate failure",
    )
    _ = run_p.add_argument("--upload", nargs="+", help="Upload PDFs/data files for inclusion")
    _ = run_p.add_argument("--upload-dir", help="Upload directory of PDFs/data files")
    val_p = sub.add_parser("validate", help="Validate config file")
    _ = val_p.add_argument(
        "--config",
        "-c",
        default=None,
        help="Config file (default: auto-detect config.arc.yaml or config.yaml)",
    )
    _ = val_p.add_argument(
        "--no-check-paths", action="store_true", help="Skip path existence checks"
    )

    doc_p = sub.add_parser("doctor", help="Check environment and configuration health")
    _ = doc_p.add_argument(
        "--config",
        "-c",
        default=None,
        help="Config file (default: auto-detect config.arc.yaml or config.yaml)",
    )
    _ = doc_p.add_argument("--output", "-o", help="Write JSON report to file")

    init_p = sub.add_parser("init", help="Create config.arc.yaml from example template")
    _ = init_p.add_argument(
        "--force", action="store_true", help="Overwrite existing config.arc.yaml"
    )

    _ = sub.add_parser("setup", help="Check and install optional tools (OpenCode, etc.)")

    rpt_p = sub.add_parser("report", help="Generate human-readable run report")
    _ = rpt_p.add_argument("--run-dir", required=True, help="Path to run artifacts directory")
    _ = rpt_p.add_argument("--output", "-o", help="Write report to file")

    # A: Web platform
    srv_p = sub.add_parser("serve", help="Start the web server")
    _ = srv_p.add_argument("--config", "-c", default="config.yaml", help="Config file path")
    _ = srv_p.add_argument("--host", default="", help="Host to bind (default from config)")
    _ = srv_p.add_argument("--port", type=int, default=0, help="Port (default from config)")
    _ = srv_p.add_argument("--monitor-dir", help="Artifacts dir to monitor")

    dash_p = sub.add_parser("dashboard", help="Start dashboard-only server")
    _ = dash_p.add_argument("--config", "-c", default="config.yaml", help="Config file path")
    _ = dash_p.add_argument("--host", default="", help="Host to bind")
    _ = dash_p.add_argument("--port", type=int, default=0, help="Port")
    _ = dash_p.add_argument("--monitor-dir", help="Artifacts dir to monitor")

    wiz_p = sub.add_parser("wizard", help="Run the setup wizard")
    _ = wiz_p.add_argument("--output", "-o", help="Write config to file")

    # Headless runners for external apps
    reasoner_p = sub.add_parser("run-reasoner", help="Run the Reasoner application headlessly")
    _ = reasoner_p.add_argument("--problem", "-p", required=True, help="Problem statement to solve")
    _ = reasoner_p.add_argument(
        "--preset", default="multi-perspective-budget", help="Routing preset to run"
    )
    _ = reasoner_p.add_argument("--output", "-o", help="Output JSON path for pipeline state")
    _ = reasoner_p.add_argument(
        "--path",
        default=r"E:\Documents\Vibe-Coding\Reasoner",
        help="Path to Reasoner repository",
    )
    _ = reasoner_p.add_argument(
        "--sequential", action="store_true", help="Run perspectives sequentially"
    )
    _ = reasoner_p.add_argument(
        "--quiet", action="store_true", help="Suppress phase-by-phase logging"
    )

    orchestrator_p = sub.add_parser("run-orchestrator", help="Run the AI Orchestrator headlessly")
    _ = orchestrator_p.add_argument("--project", "-p", required=True, help="Project description")
    _ = orchestrator_p.add_argument(
        "--budget", "-b", type=float, default=8.0, help="Max budget in USD"
    )
    _ = orchestrator_p.add_argument(
        "--output-dir", "-o", help="Output directory for generated files"
    )
    _ = orchestrator_p.add_argument(
        "--path", required=True, help="Path to AI Orchestrator repository"
    )

    # C1: Multi-project management
    proj_p = sub.add_parser("project", help="Multi-project management")
    _ = proj_p.add_argument(
        "project_action",
        choices=["list", "status", "create", "switch", "compare"],
        help="Project action",
    )
    _ = proj_p.add_argument("--name", "-n", help="Project name")
    _ = proj_p.add_argument("--names", nargs="*", help="Project names (for compare)")
    _ = proj_p.add_argument("--topic", "-t", help="Research topic")
    _ = proj_p.add_argument("--config", "-c", default="config.yaml", help="Config file path")

    # C3: MCP integration
    mcp_p = sub.add_parser("mcp", help="MCP integration")
    _ = mcp_p.add_argument("--start", action="store_true", help="Start MCP server")

    # C4: Overleaf sync
    ovl_p = sub.add_parser("overleaf", help="Overleaf bidirectional sync")
    _ = ovl_p.add_argument("--sync", action="store_true", help="Run sync")
    _ = ovl_p.add_argument("--status", action="store_true", help="Show status")
    _ = ovl_p.add_argument("--run-dir", help="Run artifacts directory")
    _ = ovl_p.add_argument("--config", "-c", default="config.yaml", help="Config file path")

    # D1: Research trend tracking
    trends_p = sub.add_parser("trends", help="Research trend tracking")
    _ = trends_p.add_argument("--digest", action="store_true", help="Generate daily digest")
    _ = trends_p.add_argument("--analyze", action="store_true", help="Analyze trends")
    _ = trends_p.add_argument(
        "--suggest-topics",
        action="store_true",
        help="Suggest research topics and check that they are new (calls a paid model)",
    )
    _ = trends_p.add_argument("--count", type=int, default=8, help="Most topics to suggest")
    _ = trends_p.add_argument("--top", type=int, default=5, help="Most topics to keep after checks")
    _ = trends_p.add_argument(
        "--no-check", action="store_true", help="Skip the novelty and journal checks"
    )
    _ = trends_p.add_argument(
        "--max-hours", type=float, default=24, help="Computing time a topic may need"
    )
    _ = trends_p.add_argument(
        "--until-year", type=int, default=0, help="Ignore papers after this year"
    )
    _ = trends_p.add_argument("--output", "-o", help="Folder for topics.md and topics.json")
    _ = trends_p.add_argument("--config", "-c", default="config.yaml", help="Config file path")
    _ = trends_p.add_argument("--domains", nargs="+", help="Override domains")

    # A1: New workflow commands
    lit_p = sub.add_parser("literature", help="Run literature-only workflow")
    _ = lit_p.add_argument("--topic", "-t", required=True, help="Research topic")
    _ = lit_p.add_argument("--preset", default="ml-conference", help="Preset to use")
    _ = lit_p.add_argument("--upload", nargs="+", help="Upload specific PDFs")
    _ = lit_p.add_argument("--upload-dir", help="Upload directory of PDFs")
    _ = lit_p.add_argument("--min-papers", type=int, default=30, help="Minimum papers to find")
    _ = lit_p.add_argument("--config", "-c", default=None, help="Config file path")

    write_p = sub.add_parser("write", help="Write paper from existing results")
    _ = write_p.add_argument("--topic", "-t", required=True, help="Research topic")
    _ = write_p.add_argument("--data", nargs="+", help="Experiment data files")
    _ = write_p.add_argument("--figures", nargs="+", help="Figure files")
    _ = write_p.add_argument("--preset", default="ml-conference", help="Preset to use")
    _ = write_p.add_argument("--config", "-c", default=None, help="Config file path")

    exp_p = sub.add_parser("experiment", help="Run experiment-only workflow")
    _ = exp_p.add_argument("--hypothesis", required=True, help="Hypothesis to test")
    _ = exp_p.add_argument("--context", help="Background context file")
    _ = exp_p.add_argument("--preset", default="ml-conference", help="Preset to use")
    _ = exp_p.add_argument("--config", "-c", default=None, help="Config file path")

    rev_p = sub.add_parser("review", help="Review existing manuscript")
    _ = rev_p.add_argument("--manuscript", required=True, help="Manuscript PDF")
    _ = rev_p.add_argument("--venue", help="Target venue (neurips, icml, etc.)")
    _ = rev_p.add_argument("--config", "-c", default=None, help="Config file path")

    rebut_p = sub.add_parser("rebuttal", help="Generate rebuttal letter")
    _ = rebut_p.add_argument("--manuscript", required=True, help="Manuscript PDF")
    _ = rebut_p.add_argument("--reviews", required=True, help="Reviewer comments file")
    _ = rebut_p.add_argument("--config", "-c", default=None, help="Config file path")

    survey_p = sub.add_parser("survey", help="Write literature review paper")
    _ = survey_p.add_argument("--topic", "-t", required=True, help="Review topic")
    _ = survey_p.add_argument("--preset", default="ml-conference", help="Preset to use")
    _ = survey_p.add_argument("--config", "-c", default=None, help="Config file path")
    _ = survey_p.add_argument("--output", "-o", default=None, help="Output file path")
    _ = survey_p.add_argument(
        "--yes", "-y", action="store_true", help="Skip cost confirmation prompt"
    )

    eval_p = sub.add_parser("eval", help="Evaluate generated papers (citations, pairwise judge)")
    eval_sub = eval_p.add_subparsers(dest="eval_command")
    ev_cit = eval_sub.add_parser(
        "citations", help="Citation precision/recall/F1 from two .bib files"
    )
    _ = ev_cit.add_argument("--generated", required=True, help="Generated paper's .bib")
    _ = ev_cit.add_argument("--reference", required=True, help="Reference .bib")
    _ = ev_cit.add_argument("--p0", help="Comma-separated reference cite keys that are P0")
    ev_sxs = eval_sub.add_parser("sxs", help="Order-swapped pairwise paper judge")
    _ = ev_sxs.add_argument("--a", nargs="+", required=True, help="Paper A markdown file(s)")
    _ = ev_sxs.add_argument("--b", nargs="+", required=True, help="Paper B markdown file(s)")
    _ = ev_sxs.add_argument("--config", help="Config path")
    _ = ev_sxs.add_argument("--judge-model", help="Judge model (should differ from the writer's)")
    _ = ev_sxs.add_argument("--output", "-o", help="Write the JSON report here")
    _ = ev_sxs.add_argument("--dry-run", action="store_true", help="Validate inputs, no LLM calls")

    # D4: Conference deadline calendar
    cal_p = sub.add_parser("calendar", help="Conference deadline calendar")
    _ = cal_p.add_argument("--upcoming", action="store_true", help="Show upcoming deadlines")
    _ = cal_p.add_argument("--plan", help="Generate submission timeline for a venue")
    _ = cal_p.add_argument("--domains", nargs="+", help="Filter by domain")

    # Claude Scholar enhancement commands
    setup_claude_scholar_commands(sub)

    args = parser.parse_args(argv)

    command = cast(str | None, args.command)

    if command == "run":
        return cmd_run(args)
    elif command == "run-reasoner":
        return cmd_run_reasoner(args)
    elif command == "run-orchestrator":
        return cmd_run_orchestrator(args)
    elif command == "validate":
        return cmd_validate(args)
    elif command == "doctor":
        return cmd_doctor(args)
    elif command == "init":
        return cmd_init(args)
    elif command == "setup":
        return cmd_setup(args)
    elif command == "report":
        return cmd_report(args)
    elif command == "serve":
        return cmd_serve(args)
    elif command == "dashboard":
        return cmd_dashboard(args)
    elif command == "wizard":
        return cmd_wizard(args)
    elif command == "project":
        return cmd_project(args)
    elif command == "mcp":
        return cmd_mcp(args)
    elif command == "overleaf":
        return cmd_overleaf(args)
    elif command == "trends":
        return cmd_trends(args)
    elif command == "calendar":
        return cmd_calendar(args)
    elif command == "literature":
        return cmd_literature(args)
    elif command == "write":
        return cmd_write(args)
    elif command == "experiment":
        return cmd_experiment(args)
    elif command == "review":
        return cmd_review(args)
    elif command == "rebuttal":
        return cmd_rebuttal(args)
    elif command == "survey":
        return cmd_survey(args)
    elif command == "eval":
        return cmd_eval(args)
    # Claude Scholar commands
    elif command == "analyze-results":
        return cmd_analyze_results(args)
    elif command == "rebuttal-enhanced":
        return cmd_rebuttal_enhanced(args)
    elif command == "anti-ai-editing":
        return cmd_anti_ai_editing(args)
    elif command == "obsidian-init":
        return cmd_obsidian_init(args)
    else:
        parser.print_help()
        return 0


if __name__ == "__main__":
    sys.exit(main())
