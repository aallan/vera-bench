"""CLI entry point for vera-bench."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table

from vera_bench.results_path import result_filename

console = Console()

_VERSION_RE = re.compile(r"\d+\.\d+(?:\.\d+)?")


def _repo_root() -> Path:
    return Path(__file__).parent.parent


def _parse_version_banner(raw: str) -> str:
    """Pull a bare version number out of a compiler's --version output.

    Banners vary in shape: `aver --version` prints a single line
    (`aver 0.27.1`), while `ailang --version` prints seven — commit hash,
    build stamp and copyright included. Only the first line carries the
    version, and only the numeric token belongs in a result filename,
    which is built by hyphen-joining these fragments. Returning the raw
    banner puts newlines and spaces into that filename; callers treat
    "unknown" as "omit the version from the name" instead.
    """
    stripped = raw.strip()
    first_line = stripped.splitlines()[0] if stripped else ""
    match = _VERSION_RE.search(first_line)
    return match.group(0) if match else "unknown"


@click.group()
@click.version_option(package_name="vera-bench")
def main():
    """VeraBench — benchmark suite for the Vera programming language."""


@main.command()
@click.option(
    "--problems-dir",
    type=click.Path(exists=True, path_type=Path),
    default=None,
)
@click.option(
    "--solutions-dir",
    type=click.Path(exists=True, path_type=Path),
    default=None,
)
def validate(problems_dir: Path | None, solutions_dir: Path | None):
    """Validate all problem definitions and canonical solutions."""
    from vera_bench.validate import run_validation

    raise SystemExit(run_validation(problems_dir, solutions_dir))


@main.command()
@click.option("--model", required=True, help="Model identifier")
@click.option("--tier", type=int, default=None, help="Run only this tier (1-5)")
@click.option("--problem", default=None, help="Run only this problem ID")
@click.option(
    "--language",
    type=click.Choice(["vera", "python", "typescript", "aver", "ailang", "buildlang"]),
    default="vera",
    help="Target language for code generation",
)
@click.option(
    "--mode",
    type=click.Choice(["full-spec", "spec-from-nl"]),
    default="full-spec",
)
@click.option(
    "--skill-md",
    type=click.Path(exists=True, path_type=Path),
    default=None,
)
@click.option(
    "--output-dir",
    type=click.Path(path_type=Path),
    default=None,
)
@click.option(
    "--max-tokens",
    type=int,
    default=4096,
    help="Max tokens for LLM response",
)
@click.option(
    "--keep-temps",
    is_flag=True,
    help="Keep temporary generated files",
)
@click.option(
    "--no-store-code",
    is_flag=True,
    help=(
        "Do not save each attempt's generated code beside the results. "
        "Storage is on by default: without it a finished run cannot be "
        "re-graded or inspected, only re-bought."
    ),
)
@click.option(
    "--parallel",
    type=click.IntRange(min=1),
    default=1,
    show_default=True,
    help=(
        "Run N problems concurrently via ThreadPoolExecutor. "
        "Use >1 for slow models (e.g. Kimi K2.5). "
        "Each worker is I/O-bound on its LLM call + subprocess runs."
    ),
)
def run(
    model: str,
    tier: int | None,
    problem: str | None,
    language: str,
    mode: str,
    skill_md: Path | None,
    output_dir: Path | None,
    max_tokens: int,
    keep_temps: bool,
    no_store_code: bool,
    parallel: int,
):
    """Run benchmark against an LLM model."""
    from vera_bench.metrics import compute_metrics
    from vera_bench.models import create_client
    from vera_bench.prompts import load_skill_md
    from vera_bench.runner import run_benchmark
    from vera_bench.vera_runner import VeraRunner

    # Warn on flags that are ignored for the selected language.
    # Languages that consume --skill-md as their language-reference doc are
    # excluded: Vera (SKILL.md), Aver (llms.txt), AILANG (embedded prompt).
    if language not in ("vera", "aver", "ailang", "buildlang"):
        if skill_md is not None:
            console.print(
                f"[yellow]Warning: --skill-md is ignored "
                f"with --language {language}[/yellow]"
            )
        if mode != "full-spec":
            console.print(
                f"[yellow]Warning: --mode is ignored "
                f"with --language {language}[/yellow]"
            )
    if language == "aver" and mode != "full-spec":
        console.print(
            f"[yellow]Warning: --mode {mode} is ignored with --language aver[/yellow]"
        )

    root = _repo_root()

    # Load problems
    problems_dir = root / "problems"
    problem_files = sorted(problems_dir.rglob("VB_*.json"))
    problems = []
    for pf in problem_files:
        with open(pf, encoding="utf-8") as f:
            p = json.load(f)
        if tier and p.get("tier") != tier:
            continue
        if problem and p.get("id") != problem:
            continue
        problems.append(p)

    if not problems:
        console.print("[red]No matching problems found.[/red]")
        raise SystemExit(1)

    console.print(f"Found {len(problems)} problems to evaluate.\n")

    # Load language spec (SKILL.md for Vera, llms.txt for Aver)
    skill_content = ""
    if language == "vera":
        import hashlib

        from vera_bench.prompts import SKILL_MD_URL

        source = str(skill_md) if skill_md else SKILL_MD_URL
        skill_content = load_skill_md(skill_md)
        content_hash = hashlib.sha256(skill_content.encode()).hexdigest()[:12]
        console.print(f"SKILL.md: {source} ({content_hash})")
    elif language == "aver":
        import hashlib

        from vera_bench.prompts import AVER_LLMS_TXT_URL, load_aver_llms_txt

        source = str(skill_md) if skill_md else AVER_LLMS_TXT_URL
        skill_content = load_aver_llms_txt(skill_md)
        content_hash = hashlib.sha256(skill_content.encode()).hexdigest()[:12]
        console.print(f"llms.txt: {source} ({content_hash})")
    elif language == "ailang":
        import hashlib

        from vera_bench.prompts import load_ailang_prompt

        source = str(skill_md) if skill_md else "ailang prompt --source embedded"
        skill_content = load_ailang_prompt(skill_md)
        content_hash = hashlib.sha256(skill_content.encode()).hexdigest()[:12]
        console.print(f"AILANG prompt: {source} ({content_hash})")
    elif language == "buildlang":
        import hashlib

        from vera_bench.prompts import BUILDLANG_SKILL_MD_URL, load_buildlang_skill_md

        source = str(skill_md) if skill_md else BUILDLANG_SKILL_MD_URL
        skill_content = load_buildlang_skill_md(skill_md)
        content_hash = hashlib.sha256(skill_content.encode()).hexdigest()[:12]
        console.print(f"BuildLang SKILL.md: {source} ({content_hash})")

    # Versions
    import vera_bench

    bench_ver = vera_bench.__version__

    # Create clients
    client = create_client(model)
    vera = VeraRunner() if language == "vera" else None
    vera_ver = vera.version() if vera else ""

    # Get Aver version if running Aver
    aver_ver = ""
    if language == "aver":
        import subprocess as _sp

        try:
            _av_proc = _sp.run(  # noqa: S603
                ["aver", "--version"],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if _av_proc.returncode != 0:
                console.print(
                    "[red]Error: aver --version failed "
                    f"(exit {_av_proc.returncode}). "
                    "Check your aver installation.[/red]"
                )
                raise SystemExit(1)
            aver_ver = _parse_version_banner(_av_proc.stdout)
        except _sp.TimeoutExpired:
            console.print(
                "[red]Error: aver --version timed out after 5s. "
                "Check your aver installation.[/red]"
            )
            raise SystemExit(1)
        except FileNotFoundError:
            console.print(
                "[red]Error: aver not found on PATH. "
                "Install with: cargo install aver-lang[/red]"
            )
            raise SystemExit(1)

    # Get AILANG version if running AILANG
    ailang_ver = ""
    if language == "ailang":
        import subprocess as _sp

        try:
            _al_proc = _sp.run(  # noqa: S603
                ["ailang", "--version"],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if _al_proc.returncode != 0:
                console.print(
                    "[red]Error: ailang --version failed "
                    f"(exit {_al_proc.returncode}). "
                    "Check your ailang installation.[/red]"
                )
                raise SystemExit(1)
            ailang_ver = _parse_version_banner(_al_proc.stdout)
        except _sp.TimeoutExpired:
            # Distinct from not-found: the binary exists but is wedged.
            # Reporting "not on PATH" here sends you to reinstall
            # something that is already installed.
            console.print(
                "[red]Error: ailang --version timed out after 5s. "
                "Check your ailang installation.[/red]"
            )
            raise SystemExit(1)
        except FileNotFoundError:
            console.print(
                "[red]Error: ailang not found on PATH. "
                "Install from https://github.com/sunholo-data/ailang[/red]"
            )
            raise SystemExit(1)

    buildlang_ver = ""
    if language == "buildlang":
        import subprocess as _sp

        try:
            _bl_proc = _sp.run(  # noqa: S603
                ["buildc", "--version"],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if _bl_proc.returncode != 0:
                console.print(
                    "[red]Error: buildc --version failed "
                    f"(exit {_bl_proc.returncode}). "
                    "Check your buildc installation.[/red]"
                )
                raise SystemExit(1)
            buildlang_ver = _parse_version_banner(_bl_proc.stdout)
        except _sp.TimeoutExpired:
            console.print(
                "[red]Error: buildc --version timed out after 5s. "
                "Check your buildc installation.[/red]"
            )
            raise SystemExit(1)
        except FileNotFoundError:
            console.print(
                "[red]Error: buildc not found on PATH. "
                "Install from https://github.com/HarperZ9/buildlang/releases[/red]"
            )
            raise SystemExit(1)

    # The filename is a contract with scripts/run_sweep.sh, which
    # predicts it to decide whether a target is already done. One
    # construction, in vera_bench.results_path, so the two cannot drift.
    if output_dir is None:
        output_dir = root / "results"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / result_filename(
        model,
        bench_ver,
        language=language,
        mode=mode,
        vera_version=vera_ver,
        aver_version=aver_ver,
        ailang_version=ailang_ver,
        buildlang_version=buildlang_ver,
    )

    # Truncate stale results from previous runs. The stored code goes
    # with them: `run` has no resume, so leaving a previous run's files
    # would pair fresh rows with stale code under the same names — the
    # kind of mislabelling that is invisible until someone trusts it.
    if output_path.exists():
        output_path.unlink()
    stale_code = output_path.parent / "code" / output_path.stem
    if stale_code.is_dir():
        shutil.rmtree(stale_code)

    console.print(f"Model:    {model}")
    console.print(f"Language: {language}")
    console.print(f"Mode:     {mode}")
    console.print(f"Bench:    v{bench_ver}")
    if aver_ver:
        console.print(f"Aver:     v{aver_ver}")
    if vera_ver:
        console.print(f"Vera:     v{vera_ver}")
    if ailang_ver:
        console.print(f"AILANG:   v{ailang_ver}")
    if buildlang_ver:
        console.print(f"BuildLang: v{buildlang_ver}")
    # soft_wrap: rich wraps at the console width (80 when not a tty, as
    # in CI and when piping a sweep log to a file), which breaks a long
    # result path across lines mid-token. The path is meant to be
    # copy-pasteable and greppable, so let it overflow instead.
    console.print(f"Output:   {output_path}\n", soft_wrap=True)

    # Run benchmark
    results = run_benchmark(
        problems=problems,
        client=client,
        skill_md=skill_content,
        vera=vera,
        mode=mode,
        language=language,
        output_path=output_path,
        max_tokens=max_tokens,
        keep_temps=keep_temps,
        bench_version=bench_ver,
        vera_version=vera_ver,
        parallel=parallel,
        store_generated_code=not no_store_code,
    )

    # Print summary
    if results:
        metrics = compute_metrics([json.loads(r.to_jsonl()) for r in results])
        _print_metrics(model, metrics, language=language)

    console.print(f"\nResults written to {output_path}")


def _fmt_rate(rate: float | None) -> str:
    if rate is None:
        return "-"
    return f"{rate * 100:.0f}%"


def _print_metrics(model: str, metrics, language: str = "vera") -> None:
    """Print a summary metrics table."""
    table = Table(title=f"Results: {model}")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")

    table.add_row("Problems", str(metrics.total_problems))
    table.add_row("check@1", _fmt_rate(metrics.check_rate))
    if language in ("vera", "aver", "buildlang"):
        table.add_row("verify@1", _fmt_rate(metrics.verify_rate))
        table.add_row("fix@1", _fmt_rate(metrics.fix_rate))
    # run_correct is measured over the problems that compiled, not over
    # all of them, so state the denominator rather than leaving the
    # reader to assume it is total_problems.
    eligible = getattr(metrics, "run_eligible", 0)
    run_cell = _fmt_rate(metrics.run_correct_rate)
    if eligible and eligible != metrics.total_problems:
        run_cell = f"{run_cell} ({eligible}/{metrics.total_problems} graded)"
    table.add_row("run_correct", run_cell)

    # Printed unconditionally when non-zero. A run where most calls died
    # at the API otherwise looks entirely healthy: check@1 drops, which
    # is a normal result for a model struggling with Vera, while
    # run_correct rises because the failures left its denominator.
    errored = getattr(metrics, "errored", 0)
    if errored:
        table.add_row(
            "[red]errored[/red]",
            f"[red]{errored}/{metrics.total_problems}[/red]",
        )

    if metrics.by_tier:
        table.add_section()
        for t in sorted(metrics.by_tier):
            tm = metrics.by_tier[t]
            table.add_row(
                f"Tier {t} check@1",
                f"{_fmt_rate(tm.check_rate)} ({tm.count})",
            )

    console.print(table)


@main.command()
@click.argument("results_dir", type=click.Path(exists=True, path_type=Path))
def report(results_dir: Path):
    """Generate markdown report from results directory."""
    from vera_bench.report import generate_report

    md = generate_report(results_dir)
    console.print(md)
    summary = results_dir / "summary.md"
    if summary.exists():
        console.print(f"\nReport written to {summary}")


@main.command()
@click.option(
    "--language",
    type=click.Choice(["python", "typescript", "aver", "ailang", "buildlang"]),
    default="python",
    help="Baseline language to run",
)
@click.option(
    "--output-dir",
    type=click.Path(path_type=Path),
    default=None,
)
def baselines(language: str, output_dir: Path | None):
    """Run baseline solutions against test cases."""
    import vera_bench
    from vera_bench.baseline_runner import run_all_baselines
    from vera_bench.metrics import compute_metrics

    bench_ver = vera_bench.__version__

    root = _repo_root()

    # Load all problems
    problems_dir = root / "problems"
    problem_files = sorted(problems_dir.rglob("VB_*.json"))
    problems = []
    for pf in problem_files:
        with open(pf, encoding="utf-8") as f:
            problems.append(json.load(f))

    console.print(f"Found {len(problems)} problems.\n")

    # Set up output
    solutions_dir = root / "solutions"
    if output_dir is None:
        output_dir = root / "results"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{language}-baseline.jsonl"

    # Fail fast if buildc is not on PATH before truncating prior results
    if language == "buildlang":
        import shutil as _shutil

        if _shutil.which("buildc") is None:
            console.print(
                "[red]Error: buildc not found on PATH. "
                "Install from https://github.com/HarperZ9/buildlang/releases[/red]"
            )
            raise SystemExit(1)

    # Truncate stale results from previous runs
    if output_path.exists():
        output_path.unlink()

    # Fail fast if aver is not on PATH
    if language == "aver":
        import shutil as _shutil

        if _shutil.which("aver") is None:
            console.print(
                "[red]Error: aver not found on PATH. "
                "Install with: cargo install aver-lang[/red]"
            )
            raise SystemExit(1)

    # Fail fast if ailang is not on PATH
    if language == "ailang":
        import shutil as _shutil

        if _shutil.which("ailang") is None:
            console.print(
                "[red]Error: ailang not found on PATH. "
                "Install from https://github.com/sunholo-data/ailang "
                "(make install)[/red]"
            )
            raise SystemExit(1)

    console.print(f"Language: {language}")
    # soft_wrap: rich wraps at the console width (80 when not a tty, as
    # in CI and when piping a sweep log to a file), which breaks a long
    # result path across lines mid-token. The path is meant to be
    # copy-pasteable and greppable, so let it overflow instead.
    console.print(f"Output:   {output_path}\n", soft_wrap=True)

    # Run baselines
    results = run_all_baselines(
        problems=problems,
        solutions_dir=solutions_dir,
        output_path=output_path,
        language=language,
        bench_version=bench_ver,
    )

    # Print summary
    if results:
        metrics = compute_metrics([json.loads(r.to_jsonl()) for r in results])
        _print_metrics(f"{language}-baseline", metrics, language=language)

    console.print(f"\nResults written to {output_path}")
