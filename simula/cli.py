from __future__ import annotations

import argparse
import asyncio
import time

from .config import load_config
from .console import error, info, phase, set_quiet
from .evaluate import run_evaluation
from .generate import generate_dataset
from .hub import push_to_hub, stage_for_hub
from .models import ModelRouter
from .taxonomy import build_taxonomy
from .utils import artifact_path, summarize_cost, write_json


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main(argv))


def _run_header(cfg, resume: bool) -> None:
    # Echo the run's key parameters up front so a long generate/run isn't a silent black box.
    # One key per line. phase() supplies the blank line above (separating it from the shell prompt);
    # the trailing blank here plus the taxonomy phase's own blank give two lines before the build.
    models = cfg.models
    fmt = "text" if cfg.is_schema_free else "json"
    phase(f"{cfg.project.name} → {cfg.output_dir}")
    info(f"[dim]format = {fmt}[/dim]")
    info(f"[dim]target = {cfg.generation.target_size}[/dim]")
    info(f"[dim]resume = {resume}[/dim]")
    info("[dim]models:[/dim]")
    info(f"[dim]  strategic = {models.strategic.model}[/dim]")
    info(f"[dim]  bulk      = {models.bulk.model}[/dim]")
    info(f"[dim]  critic    = {models.critic.model}[/dim]")
    info("")


async def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="simula", description="Schema-driven synthetic data generator.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "taxonomy", "generate", "evaluate", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("config")
        cmd.add_argument("--quiet", action="store_true", help="Suppress live spinners/progress bars (keep phase markers and the final summary).")
        if name in {"generate", "run"}:
            resume = cmd.add_mutually_exclusive_group()
            resume.add_argument("--resume", dest="resume", action="store_true", default=True)
            resume.add_argument("--no-resume", dest="resume", action="store_false")
            cmd.add_argument(
                "--stop-after",
                choices=["taxonomy", "strategies", "meta_prompts", "none"],
                help="Halt once this stage's artifact is written, so it can be edited before rerunning. Overrides generation.stop_after; 'none' disables a config-set stop.",
            )
    push = sub.add_parser("push", help="Upload the run's dataset to the Hugging Face Hub with a dataset card.")
    push.add_argument("config")
    push.add_argument("--repo", required=True, help="Hub dataset id, OWNER/NAME.")
    push.add_argument("--private", action="store_true", help="Create the dataset repo as private.")
    push.add_argument("--license", dest="license_id", help="License id for the card metadata, e.g. mit or cc-by-4.0.")
    push.add_argument("--dry-run", action="store_true", help="Write the card and files to <output_dir>/hub/ without uploading.")
    push.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    set_quiet(getattr(args, "quiet", False))
    cfg = None
    router = None
    try:
        cfg = load_config(args.config)
        if getattr(args, "stop_after", None):
            cfg.generation.stop_after = None if args.stop_after == "none" else args.stop_after

        # Push makes no model calls, so it builds no router and leaves cost_summary.json as the run left it.
        if args.command == "push":
            stage = stage_for_hub(
                output_dir=cfg.output_dir,
                repo_id=args.repo,
                pretty_name=cfg.project.name,
                description=cfg.description,
                output_format=cfg.output_format,
                models={role: getattr(cfg.models, role).model for role in ("strategic", "bulk", "critic")},
                license_id=args.license_id,
                config_path=cfg.path,
                prompt_module=cfg.prompts.module_path.name if cfg.prompts.module_path else None,
            )
            if args.dry_run:
                info(f"Staged the dataset card and files in {stage} (dry run, nothing uploaded)")
                return 0
            url = push_to_hub(stage, args.repo, private=args.private)
            info(f"Pushed to {url}")
            return 0

        router = ModelRouter(cfg.data)

        # Validate prints static run information and does not invoke any model calls.
        if args.command == "validate":
            info(f"Config OK: {cfg.path}")
            info(f"Output dir: {cfg.output_dir}")
            info(f"Output format: {cfg.output_format}")
            return 0

        if args.command == "taxonomy":
            taxonomy = await build_taxonomy(cfg, router)
            info("")
            info(f"Wrote taxonomy with {len(taxonomy.get('factors', []))} factors to {cfg.output_dir}")
            return 0

        if args.command == "generate":
            _run_header(cfg, args.resume)
            rows = await generate_dataset(cfg, router, resume=args.resume, quiet=args.quiet)
            info("")
            info(f"Wrote {len(rows)} final records to {cfg.output_dir}")
            return 0

        if args.command == "evaluate":
            report = await run_evaluation(cfg, router, quiet=args.quiet)
            info("")
            info(f"Wrote eval report for {report.get('count', 0)} records to {cfg.output_dir}")
            return 0

        if args.command == "run":
            # generate_dataset loads-or-builds the taxonomy itself; building it here too would
            # rebuild and overwrite an edited/earlier taxonomy on every resumed `run`.
            _run_header(cfg, args.resume)
            rows = await generate_dataset(cfg, router, resume=args.resume, quiet=args.quiet)
            report = await run_evaluation(cfg, router, quiet=args.quiet)
            info("")
            info(f"Run complete: {len(rows)} final records, eval count={report.get('count', 0)}")
            info(f"Artifacts: {cfg.output_dir}")
            return 0
    except Exception as exc:
        error(str(exc))
        return 1
    finally:
        # Flush live LLM logs and persist cost totals before the process exits.
        if router is not None:
            await router.flush_logs()
        if cfg is not None and router is not None:
            summary = summarize_cost(router.cost, time.time() - router.started)
            write_json(artifact_path(cfg.output_dir, "cost"), summary)
            if summary["total_calls"]:
                billed = f" cost=${summary['total_cost']:.4f}" if summary["total_cost"] else ""
                info(
                    f"Cost summary: calls={summary['total_calls']} in_tokens={summary['total_input_tokens']} "
                    f"out_tokens={summary['total_output_tokens']} (reasoning={summary['total_reasoning_tokens']}){billed}"
                )

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
