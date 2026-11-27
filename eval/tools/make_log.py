"""Write log.txt for one built eval case by REALLY running its scenario (Part 1).
Standard library only.

The log is the normalized STDERR of:
  - <case>/repo/run.py         for fix cases and two-function negatives
  - <case>/log_source/run.py   for unrelated-log negatives
run in a fresh temp copy of the case. Normalizing only rewrites machine paths (repo paths
become repo-relative, stdlib paths become <stdlib>/...) and CRLF to LF. log.txt keeps the
full real output, including stdlib frames.

The scenario is run twice in two different temp folders and the outputs must be identical.
An empty log, a log containing a memory address (0x...), or a log that still holds an
absolute path is refused.

Safety: this EXECUTES run.py. That is acceptable only because the owner wrote every case.

Usage:     python eval/tools/make_log.py <case_id> [--force]
Self-test: python eval/tools/make_log.py --selftest
"""
import argparse
import re
import sys
import tempfile
from pathlib import Path

import build_case as bc
import casekit

_ADDR = re.compile(r"0x[0-9a-fA-F]{6,}")


class LogError(Exception):
    """log.txt cannot be produced."""


def _scenario_subdir(spec: dict) -> str:
    return "log_source" if spec["bug_type"] == "unrelated-log" else "repo"


def _run_once(case_dir: Path, subdir: str, timeout: float):
    with casekit.temp_case(case_dir) as copy_dir:
        scenario_dir = copy_dir / subdir
        result = casekit.run_scenario(scenario_dir, timeout=timeout)
        text = casekit.normalize_log(result.stderr, scenario_dir)
    if result.timed_out:
        raise LogError(f"{subdir}/run.py timed out after {timeout:g} seconds")
    if not text.strip():
        raise LogError(f"{subdir}/run.py wrote nothing to stderr (exit code "
                       f"{result.returncode}); a log must come from a real failure, and "
                       "logging output must go to stderr")
    left = casekit.leftover_absolute_paths(text)
    if left:
        raise LogError(f"machine-specific paths are still in the log after normalizing: {left}")
    if _ADDR.search(text):
        raise LogError("the log contains a memory address (0x...), which differs between "
                       "runs; make the scenario avoid printing object reprs")
    return text, result.returncode


def capture_log(case_dir, timeout: float = 30):
    """Run the scenario twice in temp copies. Returns (normalized_text, exit_code)."""
    case_dir = Path(case_dir)
    spec = bc.load_spec(case_dir)
    subdir = _scenario_subdir(spec)
    if not (case_dir / subdir / "run.py").is_file():
        hint = f"run build_case.py {case_dir.name} first" if subdir == "repo" \
            else "add log_source/run.py"
        raise LogError(f"{subdir}/run.py not found; {hint}")

    first, code = _run_once(case_dir, subdir, timeout)
    second, _ = _run_once(case_dir, subdir, timeout)
    if first != second:
        a, b = first.split("\n"), second.split("\n")
        n = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
        left = a[n] if n < len(a) else "<end of log>"
        right = b[n] if n < len(b) else "<end of log>"
        raise LogError("the scenario output differs between two runs (non-deterministic); "
                       f"first difference at line {n + 1}: {left!r} vs {right!r}")
    return first, code


def write_log(case_dir, force: bool = False, timeout: float = 30):
    """Returns ("written" | "unchanged", exit_code). Replaces only <case>/log.txt."""
    case_dir = Path(case_dir)
    text, code = capture_log(case_dir, timeout)
    data = text.encode("utf-8")
    path = case_dir / "log.txt"
    if path.exists():
        if path.read_bytes() == data:
            return "unchanged", code
        if not force:
            raise LogError("log.txt already exists and differs from the regenerated log; "
                           "pass --force to overwrite it (only log.txt is replaced)")
    path.write_bytes(data)
    return "written", code


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Write log.txt for one built eval case.")
    ap.add_argument("case_id", nargs="?")
    ap.add_argument("--force", action="store_true",
                    help="overwrite an existing log.txt whose content differs")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    if not args.case_id:
        ap.error("case_id is required (or use --selftest)")
    case_dir = casekit.CASES_DIR / args.case_id
    if not case_dir.is_dir():
        print(f"LOG FAILED: {case_dir} does not exist")
        return 1
    try:
        status, code = write_log(case_dir, force=args.force)
    except (bc.SpecError, LogError) as exc:
        print(f"LOG FAILED: {exc}")
        return 1
    print("----- log.txt -----")
    print((case_dir / "log.txt").read_text(encoding="utf-8"), end="")
    print("-------------------")
    print(f"log.txt {status} (run.py exit code {code})")
    print(f"LOG OK: {args.case_id}")
    return 0


# -------------------------------------------------------------------- self-test
def _selftest() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(f"[{'PASS' if cond else 'FAIL'}] {name}"
              + (f"\n       {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    def raises(fn, needle: str):
        try:
            fn()
        except (bc.SpecError, LogError) as exc:
            return needle in str(exc), str(exc)
        return False, "no exception was raised"

    with tempfile.TemporaryDirectory(prefix="make_log_selftest_",
                                     ignore_cleanup_errors=True) as td:
        tmp = Path(td)
        base_root, cases = tmp / "base", tmp / "cases"
        bc._write_text(base_root / "demo" / "pkg" / "stock.py", bc._BASE_STOCK)

        def build(case_id: str) -> None:
            bc.build_case(cases / case_id, base_root=base_root)

        def scenario_case(case_id: str, run_py: str) -> Path:
            d = bc._make_case(cases, case_id, bc._spec(case_id))
            bc._write_text(d / "run.py", run_py)
            build(case_id)
            return d

        # 1-3. a real traceback through the injected bug
        d1 = bc._make_case(cases, "a_01", bc._spec("a_01"))
        build("a_01")
        text, code = capture_log(d1)
        check("traceback log: frames are repo-relative with forward slashes",
              'File "run.py", line 2, in <module>' in text
              and 'File "pkg/stock.py", line 4, in pick' in text, text)
        check("traceback log ends with the real exception and the run failed",
              text.endswith("IndexError: list index out of range\n") and code != 0, text)
        check("no temp-folder name, absolute path or CR leaks into the log",
              "evalcase_" not in text and casekit.leftover_absolute_paths(text) == []
              and "\r" not in text, text)

        # 4-7. writing, no-op, --force
        status, _ = write_log(d1)
        raw = (d1 / "log.txt").read_bytes()
        check("log.txt is the captured text as LF-only UTF-8",
              status == "written" and raw == text.encode("utf-8") and b"\r" not in raw)
        check("regenerating the same log is a no-op", write_log(d1)[0] == "unchanged")
        (d1 / "log.txt").write_bytes(b"old\n")
        ok, msg = raises(lambda: write_log(d1), "--force")
        check("a different existing log.txt is not overwritten without --force",
              ok and (d1 / "log.txt").read_bytes() == b"old\n", msg)
        check("--force overwrites it",
              write_log(d1, force=True)[0] == "written" and (d1 / "log.txt").read_bytes() == raw)

        # 8. a logging-style log (file:line, no traceback)
        d2 = scenario_case(
            "a_02",
            "import logging\n"
            'logging.basicConfig(format="%(levelname)s %(filename)s:%(lineno)d %(message)s")\n'
            'logging.getLogger("demo").error("slot count mismatch: %s", 3)\n')
        t2, _ = capture_log(d2)
        check("logging log: file:line format with no traceback",
              t2 == "ERROR run.py:3 slot count mismatch: 3\n", repr(t2))

        # 9. an unrelated-log negative takes its log from log_source/
        d3 = bc._make_case(cases, "a_03", bc._spec(
            "a_03", drop=("target",), expect="clean_failure", bug_type="unrelated-log",
            difficulty=None, injections=[]), with_inputs=False)
        bc._write_text(d3 / "log_source" / "run.py", 'data = {}\nprint(data["x"])\n')
        build("a_03")
        t3, _ = capture_log(d3)
        check("unrelated log comes from log_source/run.py",
              'File "run.py", line 2, in <module>' in t3 and "KeyError: 'x'" in t3
              and not (d3 / "repo" / "run.py").exists(), t3)

        # 10-14. refusals
        d4 = scenario_case("a_04", 'print("hello")\n')
        ok, msg = raises(lambda: capture_log(d4), "wrote nothing to stderr")
        check("a scenario that writes nothing to stderr is refused", ok, msg)
        d5 = scenario_case("a_05", "import sys\nprint(object(), file=sys.stderr)\n")
        ok, msg = raises(lambda: capture_log(d5), "memory address")
        check("a log containing a memory address is refused", ok, msg)
        d6 = scenario_case(
            "a_06", "import random\nimport sys\nprint(random.random(), file=sys.stderr)\n")
        ok, msg = raises(lambda: capture_log(d6), "differs between two runs")
        check("a non-deterministic log is refused", ok, msg)
        d7 = scenario_case("a_07", "import time\ntime.sleep(5)\n")
        ok, msg = raises(lambda: capture_log(d7, timeout=1), "timed out")
        check("a scenario that hangs is refused", ok, msg)
        d8 = bc._make_case(cases, "a_08", bc._spec("a_08"))
        ok, msg = raises(lambda: capture_log(d8), "build_case.py")
        check("an unbuilt case is refused", ok, msg)

    print("\nMAKE_LOG: ALL CHECKS PASSED" if not failures
          else f"\nMAKE_LOG: FAILED -> {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())