"""Execute Python and TypeScript baseline solutions against test cases."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.progress import Progress

from vera_bench.adt_render import (
    STDOUT_SENTINEL,
    grades_on_stdout,
)
from vera_bench.adt_render import adt_call as _adt_call
from vera_bench.adt_render import adt_expected as _adt_expected
from vera_bench.adt_render import adt_printed as _adt_printed
from vera_bench.runner import ProblemResult
from vera_bench.ts_wrapper import build_ts_wrapper, snake_to_camel
from vera_bench.vera_wrapper import Unsupported

console = Console()

_EXT = {
    "python": ".py",
    "typescript": ".ts",
    "aver": ".av",
    "ailang": ".ail",
    "buildlang": ".bld",
}


_snake_to_camel = snake_to_camel


def _find_baseline_file(
    problem_id: str,
    solutions_dir: Path,
    language: str,
) -> Path | None:
    """Find the baseline file for a problem by ID prefix match."""
    lang_dir = solutions_dir / language
    ext = _EXT.get(language, ".py")
    prefix = problem_id.replace("-", "_") + "_"
    matches = list(lang_dir.glob(f"{prefix}*{ext}"))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = [str(m) for m in matches]
        raise ValueError(f"Multiple baselines for {prefix} in {lang_dir}: {names}")
    return None


def _build_python_wrapper(
    problem: dict,
    baseline_path: Path,
) -> str:
    """Build a Python wrapper script that runs test cases."""
    entry_point = problem["entry_point"]
    test_cases = problem.get("test_cases", [])

    lines = [
        "import contextlib",
        "import io",
        "import json",
        # A returned ADT has no __eq__, so both sides are walked into a
        # comparable shape. Both are built with the SAME constructors, so
        # class names line up (#107 step 2b).
        "def _norm(v):",
        "    if isinstance(v, (bool, int, float, str)) or v is None: return v",
        "    if isinstance(v, (list, tuple)): return [_norm(x) for x in v]",
        # getattr-based, because vars() raises TypeError on a
        # __slots__ / @dataclass(slots=True) class — idiomatic modern
        # Python whose correct solutions were graded 0/N.
        "    _f = getattr(v, '__dict__', None)",
        "    if _f is None:",
        "        _s = getattr(type(v), '__slots__', ())",
        "        _s = (_s,) if isinstance(_s, str) else _s",
        "        _f = {k: getattr(v, k, None) for k in _s}",
        "    return [type(v).__name__] + [_norm(x) for x in _f.values()]",
        "import sys",
        f"sys.path.insert(0, {str(baseline_path.parent)!r})",
        # Star-import so an ADT problem's constructors come with the
        # entry point; the wrapper builds values with them.
        f"from {baseline_path.stem} import *  # noqa: F403",
        f"from {baseline_path.stem} import {entry_point}",
        "",
        "results = []",
    ]

    src_text = baseline_path.read_text(encoding="utf-8")
    for i, tc in enumerate(test_cases):
        args = tc.get("args", [])
        expected = tc.get("expected")
        if isinstance(expected, str) and expected in ("true", "false"):
            expected = expected == "true"
        args_repr = repr(args)
        expected_repr = repr(expected)
        # An ADT argument cannot be a plain literal: it has to be built
        # with the solution's own constructors (#107 step 2).
        adt_args = _adt_call(problem, src_text, "python", args)
        call_expr = adt_args if adt_args is not None else f"*{args_repr}"
        # A returned ADT has no structural equality in Python, so both
        # sides are walked into a comparable shape (#107 step 2b).
        adt_ret = _adt_expected(problem, src_text, "python", expected)
        if grades_on_stdout(problem) and not isinstance(expected, str):
            expected_repr = repr(str(expected))
        cmp_py = (
            # An @Unit problem is graded on what it PRINTED, not on the
            # None it returned (#107 step 5).
            f"_buf_{i}.getvalue().strip() == {expected_repr}.strip()"
            if grades_on_stdout(problem)
            else f"_norm(actual_{i}) == _norm({adt_ret})"
            if adt_ret is not None
            else f"actual_{i} == {expected_repr}"
        )
        lines.extend(
            [
                "try:",
                # Solutions that print would interleave with the JSON
                # result line and corrupt the protocol, so every call
                # runs under a stdout redirect. For @Unit problems the
                # captured text IS the graded answer (see cmp_py above,
                # #107 step 5); for the rest it is discarded.
                f"    _buf_{i} = io.StringIO()",
                f"    with contextlib.redirect_stdout(_buf_{i}):",
                f"        actual_{i} = {entry_point}({call_expr})",
                f"    passed_{i} = {cmp_py}",
                f'    results.append({{"passed": passed_{i},'
                f' "actual": repr(actual_{i})}})',
                "except Exception as e:",
                '    results.append({"passed": False, "error": str(e)})',
            ]
        )

    lines.append("print(json.dumps(results))")
    return "\n".join(lines)


def _build_typescript_wrapper(
    problem: dict,
    baseline_path: Path,
) -> str:
    """Build the TypeScript wrapper — one shared implementation."""
    return build_ts_wrapper(
        problem,
        baseline_path.read_text(encoding="utf-8"),
        f"./{baseline_path.name}",
    )


def _tsx_bin() -> str | None:
    """Find tsx executable, or return None if not available."""
    return shutil.which("tsx") or shutil.which("npx")


def run_python_baseline(
    problem: dict,
    solutions_dir: Path,
    work_dir: Path,
    timeout: int = 90,
) -> ProblemResult:
    """Run a Python baseline solution against test cases."""
    problem_id = problem["id"]
    test_cases = problem.get("test_cases", [])

    if not test_cases:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="python",
            attempt=1,
            check_pass=True,
            run_correct=None,
            timestamp=_now(),
        )

    baseline_path = _find_baseline_file(problem_id, solutions_dir, "python")
    if baseline_path is None:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="python",
            attempt=1,
            check_pass=False,
            error_message=f"No Python baseline found for {problem_id}",
            timestamp=_now(),
        )

    try:
        wrapper_code = _build_python_wrapper(problem, baseline_path)
    except Unsupported as e:
        # Same contract as the aver/ailang unmappable path: one problem
        # ungraded, never the whole run aborted.
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="python",
            attempt=1,
            check_pass=True,
            run_correct=None,
            error_message=f"test wrapper unavailable: {e}",
            timestamp=_now(),
        )
    wrapper_path = work_dir / f"{problem_id}_wrapper.py"
    wrapper_path.write_text(wrapper_code, encoding="utf-8")

    start = time.monotonic()
    try:
        result = subprocess.run(  # noqa: S603
            [sys.executable, str(wrapper_path)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="python",
            attempt=1,
            check_pass=True,
            run_correct=False,
            tests_total=len(test_cases),
            error_message="Execution timed out",
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    return _parse_subprocess_result(result, problem_id, "python", test_cases, start)


def run_typescript_baseline(
    problem: dict,
    solutions_dir: Path,
    work_dir: Path,
    timeout: int = 90,
) -> ProblemResult:
    """Run a TypeScript baseline solution against test cases."""
    problem_id = problem["id"]
    test_cases = problem.get("test_cases", [])

    if not test_cases:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="typescript",
            attempt=1,
            check_pass=True,
            run_correct=None,
            timestamp=_now(),
        )

    baseline_path = _find_baseline_file(problem_id, solutions_dir, "typescript")
    if baseline_path is None:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="typescript",
            attempt=1,
            check_pass=False,
            error_message=(f"No TypeScript baseline found for {problem_id}"),
            timestamp=_now(),
        )

    # Copy baseline to work_dir so relative imports work
    work_baseline = work_dir / baseline_path.name
    shutil.copy2(baseline_path, work_baseline)

    # The TS files don't export — add export wrapper
    _add_ts_export(work_baseline, problem)

    try:
        wrapper_code = _build_typescript_wrapper(problem, work_baseline)
    except Unsupported as e:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="typescript",
            attempt=1,
            check_pass=True,
            run_correct=None,
            error_message=f"test wrapper unavailable: {e}",
            timestamp=_now(),
        )
    wrapper_path = work_dir / f"{problem_id}_wrapper.ts"
    wrapper_path.write_text(wrapper_code, encoding="utf-8")

    # Find tsx/npx
    tsx_path = _tsx_bin()
    if tsx_path is None:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="typescript",
            attempt=1,
            check_pass=False,
            error_message="tsx/npx not found on PATH",
            timestamp=_now(),
        )

    if Path(tsx_path).stem.lower() == "npx":
        cmd = [tsx_path, "tsx", str(wrapper_path)]
    else:
        cmd = [tsx_path, str(wrapper_path)]

    # Strip API keys from env
    run_env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}

    start = time.monotonic()
    try:
        result = subprocess.run(  # noqa: S603
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            cwd=work_dir,
            env=run_env,
        )
    except subprocess.TimeoutExpired:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="typescript",
            attempt=1,
            check_pass=True,
            run_correct=False,
            tests_total=len(test_cases),
            error_message="Execution timed out",
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    return _parse_subprocess_result(result, problem_id, "typescript", test_cases, start)


def _add_ts_export(file_path: Path, problem: dict) -> None:
    """Add export to a TS baseline file that uses bare function decls."""
    entry_point = problem["entry_point"]
    ts_fn = _snake_to_camel(entry_point)
    content = file_path.read_text(encoding="utf-8")
    # Replace 'function name(' with 'export function name('
    if f"export function {ts_fn}" not in content:
        content = content.replace(f"function {ts_fn}(", f"export function {ts_fn}(")
        file_path.write_text(content, encoding="utf-8")


def _parse_subprocess_result(
    result: subprocess.CompletedProcess,
    problem_id: str,
    language: str,
    test_cases: list,
    start: float,
) -> ProblemResult:
    """Parse subprocess output into a ProblemResult."""
    elapsed = round(time.monotonic() - start, 2)

    if result.returncode != 0:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language=language,
            attempt=1,
            check_pass=True,
            run_correct=False,
            tests_total=len(test_cases),
            error_message=(result.stderr[:200] if result.stderr else "Non-zero exit"),
            wall_time_s=elapsed,
            timestamp=_now(),
        )

    try:
        test_results = json.loads((result.stdout or "").strip().splitlines()[-1])
    except json.JSONDecodeError:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language=language,
            attempt=1,
            check_pass=True,
            run_correct=False,
            tests_total=len(test_cases),
            error_message=f"Bad JSON output: {result.stdout[:100]}",
            wall_time_s=elapsed,
            timestamp=_now(),
        )

    tests_passed = sum(1 for r in test_results if r.get("passed"))
    # A harness-side comparator fault and a model bug used to be
    # byte-identical in JSONL (issue #72, re-instantiated for the
    # generated wrappers): surface the first per-case error.
    first_err = next(
        (
            f"test {idx}: {r['error']}"
            for idx, r in enumerate(test_results)
            if not r.get("passed") and r.get("error")
        ),
        None,
    )
    tests_total = len(test_cases)

    return ProblemResult(
        problem_id=problem_id,
        model="baseline",
        language=language,
        attempt=1,
        check_pass=True,
        run_correct=(tests_passed == tests_total),
        tests_total=tests_total,
        tests_passed=tests_passed,
        error_message=first_err,
        wall_time_s=elapsed,
        timestamp=_now(),
    )


def run_aver_baseline(
    problem: dict,
    solutions_dir: Path,
    work_dir: Path,
    timeout: int = 90,
) -> ProblemResult:
    """Run an Aver baseline solution against test cases."""
    problem_id = problem["id"]
    test_cases = problem.get("test_cases", [])

    baseline_path = _find_baseline_file(problem_id, solutions_dir, "aver")
    if baseline_path is None:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="aver",
            attempt=1,
            check_pass=False,
            error_message=f"No Aver baseline found for {problem_id}",
            timestamp=_now(),
        )

    # aver check
    run_env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    start = time.monotonic()

    try:
        check_result = subprocess.run(  # noqa: S603
            ["aver", "check", str(baseline_path)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=run_env,
        )
    except FileNotFoundError:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="aver",
            attempt=1,
            check_pass=False,
            error_message="aver not found on PATH",
            timestamp=_now(),
        )
    except subprocess.TimeoutExpired:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="aver",
            attempt=1,
            check_pass=False,
            error_message="aver check timed out",
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    if check_result.returncode != 0:
        err = (check_result.stderr or check_result.stdout)[:200]
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="aver",
            attempt=1,
            check_pass=False,
            error_message=err,
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    if not test_cases:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="aver",
            attempt=1,
            check_pass=True,
            run_correct=None,
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    # aver run — the baseline .av files have main() that prints test outputs
    try:
        run_result = subprocess.run(  # noqa: S603
            ["aver", "run", str(baseline_path)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=run_env,
        )
    except subprocess.TimeoutExpired:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="aver",
            attempt=1,
            check_pass=True,
            run_correct=False,
            tests_total=len(test_cases),
            error_message="aver run timed out",
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    elapsed = round(time.monotonic() - start, 2)

    if run_result.returncode != 0:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="aver",
            attempt=1,
            check_pass=True,
            run_correct=False,
            tests_total=len(test_cases),
            error_message=(
                run_result.stderr[:200] if run_result.stderr else "Non-zero exit"
            ),
            wall_time_s=elapsed,
            timestamp=_now(),
        )

    # Parse output: each line corresponds to one test case result
    stdout = run_result.stdout.strip()
    if grades_on_stdout(problem):
        # A case may print several lines or none, so the one-line-per-case
        # protocol cannot address them positionally. The generated main
        # prints a sentinel between cases instead (#107 step 5).
        output_lines = [c.strip() for c in stdout.split(STDOUT_SENTINEL)]
    else:
        output_lines = stdout.split("\n") if stdout else []
    tests_passed = 0

    src_text = baseline_path.read_text(encoding="utf-8")
    unmappable = False
    unmappable_reason: str | None = None
    for i, tc in enumerate(test_cases):
        expected = tc.get("expected")
        # An ADT return prints as `Cons(1, Nil)` in both Aver and AILANG,
        # which is the same syntax the renderer emits — so the printed
        # form IS the comparison, no equality instance required (#107
        # step 2b). AILANG has no derived Eq for user types, so this is
        # the only route there.
        try:
            printed = _adt_printed(problem, src_text, "aver", expected)
        except Unsupported as e:
            # This solution's constructors could not be mapped. Leave the
            # problem ungraded rather than abort every remaining one — an
            # instrumentation gap must not look like a wrong answer, and
            # must never take the run down with it. The reason travels
            # with the row: an ungraded row with no reason vanishes from
            # every counter, which is silent coverage loss.
            printed = None
            unmappable = True
            unmappable_reason = f"test wrapper unavailable: {e}"
        if unmappable:
            # Partial counts on an ungraded row invite misreading it as
            # partially graded; skip comparison outright.
            continue
        if i < len(output_lines):
            actual = output_lines[i].strip()
            if printed is not None:
                tests_passed += 1 if actual == printed else 0
            elif _aver_output_matches(actual, expected):
                tests_passed += 1

    return ProblemResult(
        problem_id=problem_id,
        model="baseline",
        language="aver",
        attempt=1,
        check_pass=True,
        run_correct=(None if unmappable else tests_passed == len(test_cases)),
        error_message=unmappable_reason,
        tests_total=len(test_cases),
        tests_passed=tests_passed,
        wall_time_s=elapsed,
        timestamp=_now(),
    )


def _normalize_aver_expected(expected) -> str:
    """Normalize expected value to match aver run output.

    Vera uses 1/0 for bools in test_cases; Aver prints true/false.
    """
    if isinstance(expected, bool):
        return "true" if expected else "false"
    if isinstance(expected, int):
        # Vera-style bool: 1 -> true, 0 -> false for Bool-returning fns
        # We can't always know, so keep as int — the caller handles matching
        return str(expected)
    if isinstance(expected, float):
        return str(expected)
    if isinstance(expected, str):
        return expected
    if isinstance(expected, list):
        items = ", ".join(_normalize_aver_expected(v) for v in expected)
        return f"[{items}]"
    return str(expected)


def _aver_output_matches(actual: str, expected) -> bool:
    """Check if aver output matches expected, handling bool normalization.

    Vera test cases use 1/0 for bools; Aver prints true/false.
    """
    expected_str = _normalize_aver_expected(expected)
    if actual == expected_str:
        return True
    # Handle Vera-style bool: expected=1 matches "true", expected=0 matches "false"
    if isinstance(expected, int) and expected in (0, 1):
        bool_str = "true" if expected == 1 else "false"
        if actual == bool_str:
            return True
    return False


def run_ailang_baseline(
    problem: dict,
    solutions_dir: Path,
    work_dir: Path,
    timeout: int = 90,
) -> ProblemResult:
    """Run an AILANG baseline solution against test cases.

    Mirrors the Aver pattern: the .ail baseline file has an
    `export func main() -> () ! {IO}` that prints each test case's
    result on its own line; the runner compares stdout line-by-line
    against the expected values.
    """
    problem_id = problem["id"]
    test_cases = problem.get("test_cases", [])

    baseline_path = _find_baseline_file(problem_id, solutions_dir, "ailang")
    if baseline_path is None:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="ailang",
            attempt=1,
            check_pass=False,
            error_message=f"No AILANG baseline found for {problem_id}",
            timestamp=_now(),
        )

    # AILANG_TRACE=off suppresses the OTLP probe + tracing overhead on every
    # invocation — significant when running 60 problems in sequence.
    run_env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    run_env["AILANG_TRACE"] = "off"
    start = time.monotonic()

    # For problems without test cases we only need check (no execution).
    # For problems WITH test cases, skip the separate check call —
    # `ailang run` already validates parse + types before executing, so
    # an explicit check is redundant. This halves the process-spawn count
    # for the typical case (~60 spawns -> ~30 spawns across the suite).
    if not test_cases:
        try:
            check_result = subprocess.run(  # noqa: S603
                ["ailang", "check", "--relax-modules", str(baseline_path)],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env=run_env,
            )
        except FileNotFoundError:
            return ProblemResult(
                problem_id=problem_id,
                model="baseline",
                language="ailang",
                attempt=1,
                check_pass=False,
                error_message="ailang not found on PATH",
                timestamp=_now(),
            )
        except subprocess.TimeoutExpired:
            return ProblemResult(
                problem_id=problem_id,
                model="baseline",
                language="ailang",
                attempt=1,
                check_pass=False,
                error_message="ailang check timed out",
                wall_time_s=round(time.monotonic() - start, 2),
                timestamp=_now(),
            )

        if check_result.returncode != 0:
            err = (check_result.stderr or check_result.stdout)[:200]
            return ProblemResult(
                problem_id=problem_id,
                model="baseline",
                language="ailang",
                attempt=1,
                check_pass=False,
                error_message=err,
                wall_time_s=round(time.monotonic() - start, 2),
                timestamp=_now(),
            )

        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="ailang",
            attempt=1,
            check_pass=True,
            run_correct=None,
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    # `ailang run` executes the file's `main` function. The IO capability
    # is required for println output. Also validates parse + types
    # internally (so we don't need a separate `ailang check` call here).
    try:
        run_result = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "ailang",
                "run",
                "--relax-modules",
                "--quiet",
                "--caps",
                "IO",
                "--entry",
                "main",
                str(baseline_path),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=run_env,
        )
    except FileNotFoundError:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="ailang",
            attempt=1,
            check_pass=False,
            error_message="ailang not found on PATH",
            timestamp=_now(),
        )
    except subprocess.TimeoutExpired:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="ailang",
            attempt=1,
            check_pass=True,
            run_correct=False,
            tests_total=len(test_cases),
            error_message="ailang run timed out",
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    elapsed = round(time.monotonic() - start, 2)

    if run_result.returncode != 0:
        # Distinguish compile-time errors (check_pass=False) from runtime
        # errors by stderr inspection. AILANG's diagnostics are tagged
        # `Error XXX_NNN` (compile) or other prefixes (runtime/operator).
        # Use a word-boundary regex rather than substring match so a future
        # AILANG release adding `Error PARSER_` wouldn't accidentally
        # match `Error PAR` and silently reclassify runtime → compile.
        # Known compile-error tag prefixes (extend when AILANG adds more):
        err = (run_result.stderr or "")[:400]
        compile_tags = ("PAR", "TC", "MOD", "ELB", "LINK", "TY")
        tag_match = re.search(r"\bError ([A-Z]+)_", err)
        if tag_match:
            is_compile_error = tag_match.group(1) in compile_tags
        else:
            is_compile_error = False
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="ailang",
            attempt=1,
            check_pass=not is_compile_error,
            run_correct=False,
            tests_total=len(test_cases),
            error_message=err[:200] if err else "Non-zero exit",
            wall_time_s=elapsed,
            timestamp=_now(),
        )

    # Parse stdout: each line corresponds to one test case result.
    # Reuses the Aver output-matching logic (handles bool 1/0 vs "true"/"false").
    stdout = run_result.stdout.strip()
    if grades_on_stdout(problem):
        # A case may print several lines or none, so the one-line-per-case
        # protocol cannot address them positionally. The generated main
        # prints a sentinel between cases instead (#107 step 5).
        output_lines = [c.strip() for c in stdout.split(STDOUT_SENTINEL)]
    else:
        output_lines = stdout.split("\n") if stdout else []
    tests_passed = 0

    ail_src = baseline_path.read_text(encoding="utf-8")
    unmappable = False
    unmappable_reason: str | None = None
    for i, tc in enumerate(test_cases):
        expected = tc.get("expected")
        # `show` renders an AILANG ADT in the same syntax the renderer
        # emits, which is the only comparison available: AILANG has no
        # derived Eq for user types (#107 step 2b).
        try:
            printed = _adt_printed(problem, ail_src, "ailang", expected)
        except Unsupported as e:
            # This solution's constructors could not be mapped. Leave the
            # problem ungraded rather than abort every remaining one — an
            # instrumentation gap must not look like a wrong answer, and
            # must never take the run down with it. The reason travels
            # with the row: an ungraded row with no reason vanishes from
            # every counter, which is silent coverage loss.
            printed = None
            unmappable = True
            unmappable_reason = f"test wrapper unavailable: {e}"
        if unmappable:
            # Partial counts on an ungraded row invite misreading it as
            # partially graded; skip comparison outright.
            continue
        if i < len(output_lines):
            actual = output_lines[i].strip()
            if printed is not None:
                tests_passed += 1 if actual == printed else 0
            elif _aver_output_matches(actual, expected):
                tests_passed += 1

    return ProblemResult(
        problem_id=problem_id,
        model="baseline",
        language="ailang",
        attempt=1,
        check_pass=True,
        run_correct=(None if unmappable else tests_passed == len(test_cases)),
        error_message=unmappable_reason,
        tests_total=len(test_cases),
        tests_passed=tests_passed,
        wall_time_s=elapsed,
        timestamp=_now(),
    )


def run_buildlang_baseline(
    problem: dict,
    solutions_dir: Path,
    work_dir: Path,
    timeout: int = 90,
) -> ProblemResult:
    """Run a BuildLang (.bld) baseline solution against check, prove, and test cases."""
    problem_id = problem["id"]
    test_cases = problem.get("test_cases", [])

    baseline_path = _find_baseline_file(problem_id, solutions_dir, "buildlang")
    if baseline_path is None:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="buildlang",
            attempt=1,
            check_pass=False,
            error_message=f"No BuildLang baseline found for {problem_id}",
            timestamp=_now(),
        )

    run_env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    start = time.monotonic()

    try:
        check_result = subprocess.run(  # noqa: S603
            ["buildc", "check", str(baseline_path)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=run_env,
        )
    except FileNotFoundError:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="buildlang",
            attempt=1,
            check_pass=False,
            error_message="buildc not found on PATH",
            timestamp=_now(),
        )
    except subprocess.TimeoutExpired:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="buildlang",
            attempt=1,
            check_pass=False,
            error_message="buildc check timed out",
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    if check_result.returncode != 0:
        err = (check_result.stderr or check_result.stdout)[:200]
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="buildlang",
            attempt=1,
            check_pass=False,
            error_message=err,
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    verify_ok: bool | None = None
    try:
        prove_result = subprocess.run(  # noqa: S603
            ["buildc", "prove", str(baseline_path)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=run_env,
        )
        verify_ok = prove_result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        verify_ok = False

    if not test_cases:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="buildlang",
            attempt=1,
            check_pass=True,
            verify_pass=verify_ok,
            run_correct=None,
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    try:
        run_result = subprocess.run(  # noqa: S603
            ["buildc", "run", str(baseline_path)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=run_env,
        )
    except subprocess.TimeoutExpired:
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="buildlang",
            attempt=1,
            check_pass=True,
            verify_pass=verify_ok,
            run_correct=False,
            tests_total=len(test_cases),
            error_message="buildc run timed out",
            wall_time_s=round(time.monotonic() - start, 2),
            timestamp=_now(),
        )

    elapsed = round(time.monotonic() - start, 2)
    if run_result.returncode != 0:
        err = (run_result.stderr or run_result.stdout)[:200]
        return ProblemResult(
            problem_id=problem_id,
            model="baseline",
            language="buildlang",
            attempt=1,
            check_pass=True,
            verify_pass=verify_ok,
            run_correct=False,
            tests_total=len(test_cases),
            error_message=err or "Non-zero exit",
            wall_time_s=elapsed,
            timestamp=_now(),
        )

    stdout = run_result.stdout.strip()
    if grades_on_stdout(problem):
        output_lines = [c.strip() for c in stdout.split(STDOUT_SENTINEL)]
    else:
        output_lines = stdout.split("\n") if stdout else []

    tests_passed = 0
    bld_src = baseline_path.read_text(encoding="utf-8")
    unmappable = False
    unmappable_reason: str | None = None
    for i, tc in enumerate(test_cases):
        expected = tc.get("expected")
        try:
            printed = _adt_printed(problem, bld_src, "buildlang", expected)
        except Unsupported as e:
            printed = None
            unmappable = True
            unmappable_reason = f"test wrapper unavailable: {e}"
        if unmappable:
            continue
        if i < len(output_lines):
            actual = output_lines[i].strip()
            if printed is not None:
                tests_passed += 1 if actual == printed else 0
            elif _aver_output_matches(actual, expected):
                tests_passed += 1

    return ProblemResult(
        problem_id=problem_id,
        model="baseline",
        language="buildlang",
        attempt=1,
        check_pass=True,
        verify_pass=verify_ok,
        run_correct=(None if unmappable else tests_passed == len(test_cases)),
        error_message=unmappable_reason,
        tests_total=len(test_cases),
        tests_passed=tests_passed,
        wall_time_s=elapsed,
        timestamp=_now(),
    )


def run_all_baselines(
    problems: list[dict],
    solutions_dir: Path,
    output_path: Path | None = None,
    language: str = "python",
    bench_version: str = "",
) -> list[ProblemResult]:
    """Run baselines for all problems. Write JSONL incrementally.

    Args:
        bench_version: vera-bench version string (e.g. "0.0.11"). Stamped onto
            every ProblemResult so baseline JSONL lines self-attribute. The
            field is part of `ProblemResult` for parity with LLM result files;
            baselines historically left it empty, which made them hard to
            attribute across version boundaries (#66).
    """
    if language not in ("python", "typescript", "aver", "ailang", "buildlang"):
        raise NotImplementedError(
            f"Baseline runner for {language!r} not yet implemented"
        )

    if language == "python":
        runner = run_python_baseline
    elif language == "typescript":
        runner = run_typescript_baseline
    elif language == "aver":
        runner = run_aver_baseline
    elif language == "ailang":
        runner = run_ailang_baseline
    elif language == "buildlang":
        runner = run_buildlang_baseline

    all_results: list[ProblemResult] = []

    # Aver validates all problems (check even without test_cases)
    if language in ("aver", "buildlang"):
        run_problems = problems
    else:
        run_problems = [p for p in problems if p.get("test_cases")]
        skipped = len(problems) - len(run_problems)
        if skipped:
            console.print(f"[dim]Skipping {skipped} problems with no test cases[/dim]")

    with tempfile.TemporaryDirectory(prefix="verabench_baseline_") as tmpdir:
        work_dir = Path(tmpdir)
        with Progress(console=console) as progress:
            task = progress.add_task("Running baselines...", total=len(run_problems))
            for problem in run_problems:
                result = runner(problem, solutions_dir, work_dir)
                # Stamp bench_version centrally rather than threading it
                # through each per-language runner's ProblemResult call sites
                # (~18 of them across this file). This keeps the attribution
                # plumbing in one place.
                result.bench_version = bench_version
                all_results.append(result)

                if output_path:
                    with open(output_path, "a", encoding="utf-8") as f:
                        f.write(result.to_jsonl() + "\n")

                progress.advance(task)

    return all_results


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
