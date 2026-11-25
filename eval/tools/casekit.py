"""Shared helpers for the evaluation harness (Part 1). Standard library only.

Run `python eval/tools/casekit.py` to execute the self-test.

Safety: run_scenario/run_tests EXECUTE the code they are given. That is acceptable
here only because the owner wrote every eval case. Do not point them at arbitrary repos.
"""
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = PROJECT_ROOT / "eval"
CASES_DIR = EVAL_DIR / "cases"
BASE_REPOS_DIR = EVAL_DIR / "base_repos"
FIXABLE_TYPES = ("function", "method")
STDLIB_DIR = sysconfig.get_paths()["stdlib"]

_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc")
_DROP_ENV = ("PYTHONWARNINGS", "PYTHONSTARTUP", "PYTHONINSPECT", "PYTHONDEVMODE",
             "PYTHONTRACEMALLOC", "PYTHONBREAKPOINT")


# ---------------------------------------------------------------- subprocesses
@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


def _decode(data) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    return data.replace("\r\n", "\n")


def _child_env(pythonpath: Path) -> dict:
    env = dict(os.environ)
    for key in _DROP_ENV:
        env.pop(key, None)
    env.update({
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(pythonpath),
    })
    return env


def run_python(args: list[str], cwd: Path, pythonpath: Path, timeout: float) -> RunResult:
    cmd = [sys.executable, *args]
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=_child_env(pythonpath),
                              capture_output=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        return RunResult(-1, _decode(exc.stdout), _decode(exc.stderr), True)
    return RunResult(proc.returncode, _decode(proc.stdout), _decode(proc.stderr))


def run_scenario(repo_dir: Path, timeout: float = 30) -> RunResult:
    """Run <repo_dir>/run.py the way a production entry point would run."""
    return run_python(["run.py"], Path(repo_dir), Path(repo_dir), timeout)


def run_tests(repo_dir: Path, tests_dir: Path, timeout: float = 60) -> RunResult:
    """Run the case's unittest files (test*.py in tests_dir) against repo_dir."""
    return run_python(["-m", "unittest", "discover", "-s", str(tests_dir), "-v"],
                      Path(repo_dir), Path(repo_dir), timeout)


_RAN = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
_FAILED = re.compile(r"^FAILED \((.*)\)$", re.MULTILINE)
_OK = re.compile(r"^OK", re.MULTILINE)


def parse_unittest(result: RunResult) -> dict:
    """Summarize a run_tests() result. unittest writes its report to stderr."""
    text = result.stderr
    m = _RAN.search(text)
    ran = int(m.group(1)) if m else 0
    failures = errors = 0
    f = _FAILED.search(text)
    if f:
        for part in f.group(1).split(","):
            key, _, value = part.strip().partition("=")
            if key == "failures":
                failures = int(value)
            elif key == "errors":
                errors = int(value)
    return {
        "ran": ran,
        "failures": failures,
        "errors": errors,
        "ok": result.returncode == 0 and ran > 0 and _OK.search(text) is not None,
        "load_error": "_FailedTest" in text,   # a test file that could not even import
        "timed_out": result.timed_out,
    }


# ------------------------------------------------------------------ temp copies
@contextmanager
def temp_case(case_dir: Path):
    """Copy a whole case folder to a fresh temp dir; yield <tmp>/case; delete it after."""
    tmp = Path(tempfile.mkdtemp(prefix="evalcase_"))
    try:
        dst = tmp / "case"
        shutil.copytree(case_dir, dst, ignore=_IGNORE)
        yield dst
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def overlay(fix_dir: Path, repo_dir: Path) -> list[str]:
    """Copy every file under fix_dir onto repo_dir (same relative paths).
    Returns the relative POSIX paths that were written."""
    written = []
    for p in sorted(Path(fix_dir).rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            rel = p.relative_to(fix_dir)
            target = Path(repo_dir) / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, target)
            written.append(rel.as_posix())
    return written


# -------------------------------------------------------------- log normalizing
_FRAME = re.compile(
    r'^(?P<indent>[ \t]*)File "(?P<path>[^"]+)", line (?P<line>\d+), in (?P<func>.*)$',
    re.MULTILINE)
_WARN = re.compile(
    r"^(?P<path>(?:[A-Za-z]:)?[^:\n]*?\.py):(?P<line>\d+): (?P<rest>\w*Warning:.*)$",
    re.MULTILINE)


def _strip_prefix(path: str, root: str):
    """Return path relative to root (POSIX style), or None if path is not under root."""
    p = os.path.normcase(os.path.normpath(path))
    r = os.path.normcase(os.path.normpath(root))
    if p == r or p.startswith(r + os.sep):
        raw_root = os.path.normpath(root)
        return os.path.normpath(path)[len(raw_root):].lstrip("\\/").replace("\\", "/")
    return None


def _map_path(path: str, roots: list):
    for root, label in roots:
        rel = _strip_prefix(path, root)
        if rel is not None:
            return label + rel
    return None


def normalize_log(text: str, repo_dir) -> str:
    """Make a captured log machine-independent: repo paths become repo-relative,
    paths inside the Python installation become <stdlib>/..., CRLF becomes LF.
    Nothing else is changed."""
    roots = [(str(repo_dir), ""), (STDLIB_DIR, "<stdlib>/")]

    def fix_frame(m):
        new = _map_path(m["path"], roots)
        if new is None:
            return m.group(0)
        return f'{m["indent"]}File "{new}", line {m["line"]}, in {m["func"]}'

    def fix_warn(m):
        new = _map_path(m["path"], roots)
        if new is None:
            return m.group(0)
        return f'{new}:{m["line"]}: {m["rest"]}'

    text = text.replace("\r\n", "\n")
    text = _FRAME.sub(fix_frame, text)
    return _WARN.sub(fix_warn, text)


def _looks_absolute(path: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", path)) or path.startswith(("/", "\\"))


def leftover_absolute_paths(text: str) -> list[str]:
    """Absolute or backslash paths still present after normalize_log (should be empty)."""
    found = [m["path"] for m in _FRAME.finditer(text) if _looks_absolute(m["path"])]
    found += [m["path"] for m in _WARN.finditer(text)
              if _looks_absolute(m["path"]) or "\\" in m["path"]]
    return found


def canonical_form(text: str) -> str:
    """Comparison form of a NORMALIZED log: stdlib frames (frame line, source line and
    ^^^^ marker lines) are dropped because their line numbers vary between Python 3.11
    patch releases. Repo frames and the exception line are kept exactly."""
    out = []
    skipping = False
    for line in text.replace("\r\n", "\n").split("\n"):
        m = _FRAME.match(line)
        if m and m["path"].startswith("<stdlib>/"):
            skipping = True
            continue
        if skipping and line.startswith("    "):
            continue
        skipping = False
        out.append(line.rstrip())
    body = "\n".join(out).strip("\n")
    return body + "\n" if body else ""


# ---------------------------------------------------------------- chunk helpers
def load_chunks(repo_dir):
    """Run the project's real chunker. Returns IngestResult(chunks, skipped)."""
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from app.ingestion.ast_chunker import ingest_repo
    return ingest_repo(repo_dir)


def find_chunk(chunks, file_path: str, qualified_name: str):
    matches = [c for c in chunks
               if c.file_path == file_path and c.qualified_name == qualified_name]
    if len(matches) != 1:
        raise LookupError(f"expected exactly one chunk for {file_path}::{qualified_name}, "
                          f"found {len(matches)}")
    return matches[0]


# -------------------------------------------------------------------- self-test
def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _calc_test(expected: str) -> str:
    return ("import unittest\nfrom calc import add\n\n\n"
            "class T(unittest.TestCase):\n    def test_add(self):\n"
            f"        self.assertEqual(add(1, 1), {expected})\n")


def _selftest() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(f"[{'PASS' if cond else 'FAIL'}] {name}"
              + (f"\n       {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    print(f"python {sys.version.split()[0]}   stdlib {STDLIB_DIR}\n")
    with tempfile.TemporaryDirectory(prefix="casekit_selftest_",
                                     ignore_cleanup_errors=True) as td:
        tmp = Path(td)

        # 1. path stripping
        root = str(tmp / "repo")
        inside = os.path.join(root, "pkg", "m.py")
        got = _strip_prefix(inside, root)
        check("strip_prefix: path inside root", got == "pkg/m.py", repr(got))
        check("strip_prefix: path outside root",
              _strip_prefix(os.path.join(str(tmp), "other", "m.py"), root) is None)
        check("strip_prefix: sibling with the same prefix is not matched",
              _strip_prefix(root + "2" + os.sep + "m.py", root) is None)

        # 2. canonical_form is a pure function
        raw = "\n".join([
            "Traceback (most recent call last):",
            '  File "run.py", line 4, in <module>',
            "    asyncio.run(f())",
            '  File "<stdlib>/asyncio/runners.py", line 190, in run',
            "    return runner.run(main)",
            "           ^^^^^^^^^^^^^^^^",
            '  File "run.py", line 3, in f',
            "    raise ValueError('x')",
            "ValueError: x",
            "",
        ])
        expected = "\n".join([
            "Traceback (most recent call last):",
            '  File "run.py", line 4, in <module>',
            "    asyncio.run(f())",
            '  File "run.py", line 3, in f',
            "    raise ValueError('x')",
            "ValueError: x",
            "",
        ])
        check("canonical_form drops only the stdlib frame", canonical_form(raw) == expected,
              canonical_form(raw))

        # 3. a real traceback from a real run (same shape as your probe)
        probe = tmp / "probe"
        _write(probe / "run.py",
               "import asyncio\nasync def f():\n    raise ValueError('x')\nasyncio.run(f())\n")
        res = run_scenario(probe)
        norm = normalize_log(res.stderr, probe)
        check("scenario exits non-zero and writes a traceback",
              res.returncode != 0 and "Traceback" in res.stderr, res.stderr)
        check("repo frames are repo-relative with forward slashes",
              'File "run.py", line 4, in <module>' in norm
              and 'File "run.py", line 3, in f' in norm, norm)
        check("stdlib frames are rewritten to <stdlib>/",
              'File "<stdlib>/asyncio/runners.py"' in norm, norm)
        left = leftover_absolute_paths(norm)
        check("no machine-specific absolute paths are left", left == [], str(left))
        canon = canonical_form(norm)
        check("canonical form has no stdlib lines and ends at the exception",
              "<stdlib>" not in canon and canon.endswith("ValueError: x\n"), canon)
        check("captured output has no carriage returns", "\r" not in res.stderr)

        # 4. the "coroutine was never awaited" warning prints a full path
        warn = tmp / "warn"
        _write(warn / "run.py", "async def g():\n    pass\n\n\ndef main():\n    g()\n\n\nmain()\n")
        wnorm = normalize_log(run_scenario(warn).stderr, warn)
        check("'never awaited' warning path is normalized",
              re.search(r"^run\.py:\d+: RuntimeWarning: coroutine 'g' was never awaited$",
                        wnorm, re.MULTILINE) is not None, wnorm)
        wleft = leftover_absolute_paths(wnorm)
        check("no absolute paths are left in the warning", wleft == [], str(wleft))

        # 5. test runner and its summary parser
        repo = tmp / "t_repo"
        _write(repo / "calc.py", "def add(a, b):\n    return a + b\n")
        _write(tmp / "t_ok" / "test_calc.py", _calc_test("2"))
        _write(tmp / "t_bad" / "test_calc.py", _calc_test("3"))
        _write(tmp / "t_imp" / "test_calc.py", "import missing_module_xyz\n")
        _write(tmp / "t_slow" / "test_calc.py",
               "import time\nimport unittest\n\n\nclass T(unittest.TestCase):\n"
               "    def test_slow(self):\n        time.sleep(5)\n")
        ok = parse_unittest(run_tests(repo, tmp / "t_ok"))
        check("passing tests are reported as ok",
              ok["ok"] and ok["ran"] == 1 and not ok["load_error"], str(ok))
        bad = parse_unittest(run_tests(repo, tmp / "t_bad"))
        check("failing tests are reported as failures",
              not bad["ok"] and bad["ran"] == 1 and bad["failures"] == 1
              and not bad["load_error"], str(bad))
        imp = parse_unittest(run_tests(repo, tmp / "t_imp"))
        check("an import error in a test file is detected as a load error",
              imp["load_error"] and not imp["ok"], str(imp))
        slow = run_tests(repo, tmp / "t_slow", timeout=1)
        check("a timeout is reported", slow.timed_out and not parse_unittest(slow)["ok"])

        # 6. the real chunker
        mini = tmp / "mini"
        _write(mini / "pkg" / "a.py",
               "def foo():\n    return 1\n\n\nclass K:\n    def bar(self):\n        return 2\n")
        ingested = load_chunks(mini)
        ids = {c.chunk_id for c in ingested.chunks}
        check("load_chunks uses the real chunker (chunk_id format)",
              ids == {"pkg/a.py::foo@1", "pkg/a.py::K@5", "pkg/a.py::K.bar@6"}, str(ids))
        check("find_chunk resolves a method",
              find_chunk(ingested.chunks, "pkg/a.py", "K.bar").start_line == 6)
        try:
            find_chunk(ingested.chunks, "pkg/a.py", "nope")
            raised = False
        except LookupError:
            raised = True
        check("find_chunk raises for an unknown name", raised)

        # 7. temp copy and overlay
        case = tmp / "case1"
        _write(case / "repo" / "x.py", "A = 1\n")
        _write(case / "fix" / "x.py", "A = 2\n")
        with temp_case(case) as copy_dir:
            written = overlay(copy_dir / "fix", copy_dir / "repo")
            copied = (copy_dir / "repo" / "x.py").read_text(encoding="utf-8")
            copy_root = copy_dir.parent
        original = (case / "repo" / "x.py").read_text(encoding="utf-8")
        check("overlay changes only the temp copy",
              written == ["x.py"] and copied == "A = 2\n" and original == "A = 1\n")
        check("the temp copy is removed afterwards", not copy_root.exists())

    print("\nCASEKIT: ALL CHECKS PASSED" if not failures else f"\nCASEKIT: FAILED -> {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(_selftest())