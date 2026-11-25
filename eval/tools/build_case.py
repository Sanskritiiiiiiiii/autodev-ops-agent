"""Build one eval case from a base repo plus a spec (Part 1). Standard library only.

You author, inside eval/cases/<case_id>/:   spec.json, run.py, tests/
(unrelated-log cases instead have log_source/run.py and no run.py/tests)
This tool generates:                        repo/ (base repo + injected bug + run.py)
                                            fix/  (the ORIGINAL base file(s) = reference fix)
make_truth.py writes truth.json and make_log.py writes log.txt afterwards.

spec.json keys:
  case_id, base_repo, split ("tuning"|"held-out"), bug_type, difficulty ("L1"|"L2"|"L3"|null),
  expect ("fix"|"clean_failure"), target ("path/file.py::Qualified.name", fix cases only),
  injections [{"file", "old", "new"}], optional "note".
  Negative cases: expect "clean_failure", difficulty null, bug_type "unrelated-log"
  (no injections) or "two-function" (injections in exactly 2 functions).

Usage:     python eval/tools/build_case.py <case_id> [--rebuild]
Self-test: python eval/tools/build_case.py --selftest
"""
import argparse
import ast
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

import casekit

BUG_TYPES = ("off-by-one", "missing-none-check", "wrong-operator", "wrong-dict-key",
             "missing-await", "bad-retry-timeout", "wrong-default-arg", "other")
NEG_TYPES = ("unrelated-log", "two-function")
DIFFICULTIES = ("L1", "L2", "L3")
SPLITS = ("tuning", "held-out")
EXPECTS = ("fix", "clean_failure")
GENERATED = ("repo", "fix", "truth.json", "log.txt")

_ID = re.compile(r"^[a-z][a-z0-9_]*$")
_TOP_KEYS = {"case_id", "base_repo", "split", "bug_type", "difficulty", "expect",
             "target", "injections", "note"}
_REQUIRED = ("case_id", "base_repo", "split", "bug_type", "difficulty", "expect", "injections")


class SpecError(Exception):
    """spec.json is invalid."""


class BuildError(Exception):
    """The case cannot be built, or the result failed a check."""


# ------------------------------------------------------------------------ spec
def _check_rel_py(path, what: str) -> None:
    if not isinstance(path, str) or not path.endswith(".py"):
        raise SpecError(f"{what}: must be a string ending in .py")
    if ("\\" in path or path.startswith("/") or re.match(r"^[A-Za-z]:", path)
            or ".." in path.split("/")):
        raise SpecError(f"{what}: must be a relative POSIX path inside the repo, got {path!r}")


def load_spec(case_dir) -> dict:
    case_dir = Path(case_dir)
    path = case_dir / "spec.json"
    if not path.is_file():
        raise SpecError(f"{path} not found")
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SpecError(f"spec.json is not valid JSON: {exc}") from exc
    if not isinstance(spec, dict):
        raise SpecError("spec.json must be a JSON object")
    unknown = set(spec) - _TOP_KEYS
    if unknown:
        raise SpecError(f"unknown keys in spec.json: {sorted(unknown)}")
    missing = [k for k in _REQUIRED if k not in spec]
    if missing:
        raise SpecError(f"missing keys in spec.json: {missing}")
    if spec["case_id"] != case_dir.name:
        raise SpecError(f"case_id {spec['case_id']!r} must equal the folder name {case_dir.name!r}")
    for key in ("case_id", "base_repo"):
        if not (isinstance(spec[key], str) and _ID.match(spec[key])):
            raise SpecError(f"{key} must match {_ID.pattern}")
    if spec["split"] not in SPLITS:
        raise SpecError(f"split must be one of {SPLITS}")
    if spec["expect"] not in EXPECTS:
        raise SpecError(f"expect must be one of {EXPECTS}")
    if "note" in spec and not isinstance(spec["note"], str):
        raise SpecError("note must be a string")

    injections = spec["injections"]
    if not isinstance(injections, list):
        raise SpecError("injections must be a list")
    for n, item in enumerate(injections, 1):
        if not isinstance(item, dict) or set(item) != {"file", "old", "new"}:
            raise SpecError(f"injection {n}: must have exactly the keys file, old, new")
        _check_rel_py(item["file"], f"injection {n} file")
        if not isinstance(item["old"], str) or not isinstance(item["new"], str) or not item["old"]:
            raise SpecError(f"injection {n}: old must be a non-empty string and new a string")
        if item["old"] == item["new"]:
            raise SpecError(f"injection {n}: old and new are identical")

    target = spec.get("target")
    if spec["expect"] == "fix":
        if spec["bug_type"] not in BUG_TYPES:
            raise SpecError(f"bug_type must be one of {BUG_TYPES} for a fix case")
        if spec["difficulty"] not in DIFFICULTIES:
            raise SpecError(f"difficulty must be one of {DIFFICULTIES} for a fix case")
        if not isinstance(target, str) or target.count("::") != 1:
            raise SpecError("target must look like 'path/file.py::Qualified.name'")
        file_part, qualified = target.split("::")
        _check_rel_py(file_part, "target file")
        if not qualified:
            raise SpecError("target has an empty qualified name")
        if not injections:
            raise SpecError("a fix case needs at least one injection")
    else:
        if spec["bug_type"] not in NEG_TYPES:
            raise SpecError(f"bug_type must be one of {NEG_TYPES} for a clean_failure case")
        if spec["difficulty"] is not None:
            raise SpecError("difficulty must be null for a clean_failure case")
        if target is not None:
            raise SpecError("a clean_failure case must not have a target")
        if spec["bug_type"] == "unrelated-log" and injections:
            raise SpecError("an unrelated-log case must have no injections")
        if spec["bug_type"] == "two-function" and len(injections) < 2:
            raise SpecError("a two-function case needs at least 2 injections")
    return spec


# ----------------------------------------------------------------- file helpers
def _read_lf_text(path: Path) -> str:
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BuildError(f"{path.name} is not valid UTF-8") from exc
    if text.startswith("\ufeff"):
        raise BuildError(f"{path.name} starts with a BOM")
    if "\r" in text:
        raise BuildError(f"{path.name} contains CR characters; eval files must use LF line endings")
    return text


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _check_base(base_dir: Path) -> None:
    for p in sorted(base_dir.rglob("*")):
        if "__pycache__" in p.parts:
            continue
        if p.is_dir() and p.name in ("test", "tests"):
            raise BuildError(f"base repos must contain no tests folder: {p.relative_to(base_dir)}")
        if p.is_file() and p.suffix == ".py":
            if p.name == "run.py" or p.name.startswith("test") or p.name.endswith("_test.py"):
                raise BuildError("base repos must contain no run.py or test files: "
                                 f"{p.relative_to(base_dir).as_posix()}")
            _read_lf_text(p)


def _check_run_py(text: str) -> None:
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise BuildError(f"run.py has a syntax error: {exc}") from exc
    if any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) for n in tree.body):
        raise BuildError("run.py must contain only module-level statements "
                         "(a def or class in it would become an indexed chunk)")


def _needs_scenario(spec: dict) -> bool:
    return spec["expect"] == "fix" or spec["bug_type"] == "two-function"


def _check_inputs(case_dir: Path, spec: dict) -> None:
    run_src = case_dir / "run.py"
    if _needs_scenario(spec):
        if not run_src.is_file():
            raise BuildError("run.py (the scenario) is missing in the case folder")
        tests = case_dir / "tests"
        test_files = sorted(tests.glob("test*.py")) if tests.is_dir() else []
        if not test_files:
            raise BuildError("tests/ must contain at least one test*.py")
        for p in [run_src, *sorted(tests.glob("*.py"))]:
            _read_lf_text(p)
        _check_run_py(_read_lf_text(run_src))
    else:
        if run_src.exists():
            raise BuildError("an unrelated-log case must not have run.py; "
                             "its log comes from log_source/run.py")
        if not (case_dir / "log_source" / "run.py").is_file():
            raise BuildError("an unrelated-log case needs log_source/run.py")


# ------------------------------------------------------------------- injections
def _plan(spec: dict, base_dir: Path, base_chunks: list):
    """Validate every injection against the ORIGINAL base files. Writes nothing.
    Returns ({rel: (base_text, buggy_text)}, [(rel, first_line, last_line, chunk)])."""
    fixable = [c for c in base_chunks if c.chunk_type in casekit.FIXABLE_TYPES]
    by_file: dict[str, list] = {}
    for item in spec["injections"]:
        by_file.setdefault(item["file"], []).append(item)

    files = {}
    hits = []
    for rel, items in by_file.items():
        path = base_dir / rel
        if not path.is_file():
            raise BuildError(f"injection file not found in the base repo: {rel}")
        text = _read_lf_text(path)
        spans = []
        for item in items:
            count = text.count(item["old"])
            if count != 1:
                raise BuildError(f"{rel}: 'old' text must occur exactly once in the base file, "
                                 f"found {count}: {item['old']!r}")
            start = text.find(item["old"])
            spans.append((start, start + len(item["old"]), item["new"]))
        spans.sort()
        for (_, end_a, _), (start_b, _, _) in zip(spans, spans[1:]):
            if end_a > start_b:
                raise BuildError(f"{rel}: two injections overlap")
        for start, end, _ in spans:
            first_line = text.count("\n", 0, start) + 1
            last_line = text.count("\n", 0, end - 1) + 1
            owners = [c for c in fixable if c.file_path == rel
                      and c.start_line <= first_line and last_line <= c.end_line]
            if not owners:
                raise BuildError(f"{rel}: lines {first_line}-{last_line} are not inside "
                                 "a function or method")
            hits.append((rel, first_line, last_line, owners[0]))
        buggy = text
        for start, end, new in sorted(spans, reverse=True):
            buggy = buggy[:start] + new + buggy[end:]
        files[rel] = (text, buggy)
    return files, hits


def _validate_kind(spec: dict, base_chunks: list, hits: list) -> set:
    """Check the injections match the case kind. Returns the set of
    (file, qualified_name) whose content is expected to change."""
    owners = {h[3].chunk_id: h[3] for h in hits}
    if spec["expect"] == "fix":
        file_part, qualified = spec["target"].split("::")
        try:
            target = casekit.find_chunk(base_chunks, file_part, qualified)
        except LookupError as exc:
            raise BuildError(str(exc)) from exc
        if target.chunk_type not in casekit.FIXABLE_TYPES:
            raise BuildError(f"target {target.chunk_id} must be a function or method chunk")
        others = sorted(cid for cid in owners if cid != target.chunk_id)
        if others:
            raise BuildError("injections must all be inside the target "
                             f"{target.chunk_id}; also found {others}")
        return {(target.file_path, target.qualified_name)}
    if spec["bug_type"] == "two-function":
        if len(owners) != 2:
            raise BuildError("a two-function case needs injections in exactly 2 different "
                             f"functions, found {len(owners)}")
        return {(c.file_path, c.qualified_name) for c in owners.values()}
    return set()


def _remove_generated(case_dir: Path, name: str) -> None:
    if name not in GENERATED:
        raise BuildError(f"refusing to delete {name!r}: not a generated file")
    path = (case_dir / name).resolve()
    if path.parent != case_dir.resolve():
        raise BuildError(f"refusing to delete {path}: not directly inside the case folder")
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


# ------------------------------------------------------------------------ build
def build_case(case_dir, rebuild: bool = False, base_root=None) -> dict:
    case_dir = Path(case_dir)
    base_root = Path(base_root) if base_root else casekit.BASE_REPOS_DIR
    spec = load_spec(case_dir)

    base_dir = base_root / spec["base_repo"]
    if not base_dir.is_dir():
        raise BuildError(f"base repo not found: {base_dir}")
    _check_base(base_dir)
    base_ingest = casekit.load_chunks(base_dir)
    if base_ingest.skipped:
        raise BuildError("the base repo has files the chunker skips: "
                         f"{[(s.file_path, s.reason) for s in base_ingest.skipped]}")
    base_chunks = base_ingest.chunks
    _check_inputs(case_dir, spec)
    files, hits = _plan(spec, base_dir, base_chunks)
    expected = _validate_kind(spec, base_chunks, hits)

    # ---- everything above is read-only; nothing has been written yet ----
    existing = [n for n in GENERATED if (case_dir / n).exists()]
    removed = []
    if existing and not rebuild:
        raise BuildError(f"already generated: {existing}. Pass --rebuild to delete and "
                         "regenerate repo/, fix/, truth.json and log.txt of this case")
    for name in existing:
        _remove_generated(case_dir, name)
        removed.append(name)

    repo_dir, fix_dir = case_dir / "repo", case_dir / "fix"
    shutil.copytree(base_dir, repo_dir, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for rel, (base_text, buggy_text) in files.items():
        _write_text(repo_dir / rel, buggy_text)
        _write_text(fix_dir / rel, base_text)
    if _needs_scenario(spec):
        shutil.copyfile(case_dir / "run.py", repo_dir / "run.py")

    # ---- post-checks on what was actually written ----
    after = casekit.load_chunks(repo_dir)
    if after.skipped:
        raise BuildError("the buggy repo has files the chunker cannot parse (did an injection "
                         f"break the syntax?): {[(s.file_path, s.reason) for s in after.skipped]}")

    def signature(chunks):
        return {(c.file_path, c.chunk_type, c.qualified_name) for c in chunks}

    added = signature(after.chunks) - signature(base_chunks)
    lost = signature(base_chunks) - signature(after.chunks)
    if added or lost:
        raise BuildError(f"the injections changed the chunk set: added={sorted(added)} "
                         f"lost={sorted(lost)}")
    if any(c.file_path == "run.py" for c in after.chunks):
        raise BuildError("run.py produced chunks")
    base_by = {(c.file_path, c.qualified_name): c for c in base_chunks
               if c.chunk_type in casekit.FIXABLE_TYPES}
    changed = {(c.file_path, c.qualified_name) for c in after.chunks
               if c.chunk_type in casekit.FIXABLE_TYPES
               and (c.file_path, c.qualified_name) in base_by
               and base_by[(c.file_path, c.qualified_name)].content != c.content}
    if changed != expected:
        raise BuildError(f"changed chunks {sorted(changed)} differ from expected {sorted(expected)}")

    return {
        "chunks": len(after.chunks),
        "fixable": sum(1 for c in after.chunks if c.chunk_type in casekit.FIXABLE_TYPES),
        "injected": [(rel, a, b, chunk.qualified_name) for rel, a, b, chunk in hits],
        "fix_files": sorted(files),
        "removed": removed,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build repo/ and fix/ for one eval case.")
    ap.add_argument("case_id", nargs="?")
    ap.add_argument("--rebuild", action="store_true",
                    help="delete and regenerate repo/, fix/, truth.json, log.txt of this case")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    if not args.case_id:
        ap.error("case_id is required (or use --selftest)")
    case_dir = casekit.CASES_DIR / args.case_id
    if not case_dir.is_dir():
        print(f"BUILD FAILED: {case_dir} does not exist")
        return 1
    try:
        info = build_case(case_dir, rebuild=args.rebuild)
    except (SpecError, BuildError) as exc:
        print(f"BUILD FAILED: {exc}")
        return 1
    if info["removed"]:
        print(f"  removed before rebuilding: {', '.join(info['removed'])}")
    print(f"  repo/: {info['chunks']} chunks ({info['fixable']} function/method)")
    for rel, first, last, qualified in info["injected"]:
        print(f"  injected: {rel} base lines {first}-{last} in {qualified}")
    print(f"  fix/: {', '.join(info['fix_files']) or '(none)'}")
    print(f"BUILD OK: {args.case_id}")
    return 0


# -------------------------------------------------------------------- self-test
_BASE_STOCK = '''def pick(slots):
    out = []
    for i in range(len(slots)):
        out.append(slots[i])
    return out


def total(items):
    return sum(items)


class Box:
    def size(self, items):
        return len(items)

    def first(self, items):
        return items[0]
'''


def _spec(case_id: str, drop=(), **over) -> dict:
    spec = {
        "case_id": case_id, "base_repo": "demo", "split": "tuning",
        "bug_type": "off-by-one", "difficulty": "L1", "expect": "fix",
        "target": "pkg/stock.py::pick",
        "injections": [{"file": "pkg/stock.py", "old": "range(len(slots))",
                        "new": "range(len(slots) + 1)"}],
    }
    spec.update(over)
    for key in drop:
        spec.pop(key, None)
    return spec


def _make_case(cases: Path, case_id: str, spec: dict, with_inputs: bool = True) -> Path:
    d = cases / case_id
    _write_text(d / "spec.json", json.dumps(spec, indent=2) + "\n")
    if with_inputs:
        _write_text(d / "run.py", "from pkg.stock import pick\nprint(pick([1, 2]))\n")
        _write_text(d / "tests" / "test_pick.py", "import unittest\n")
    return d


def _selftest() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(f"[{'PASS' if cond else 'FAIL'}] {name}"
              + (f"\n       {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    def raises(exc_type, fn, needle: str):
        try:
            fn()
        except exc_type as exc:
            return needle in str(exc), str(exc)
        return False, "no exception was raised"

    with tempfile.TemporaryDirectory(prefix="build_case_selftest_",
                                     ignore_cleanup_errors=True) as td:
        tmp = Path(td)
        base_root, cases = tmp / "base", tmp / "cases"
        _write_text(base_root / "demo" / "pkg" / "stock.py", _BASE_STOCK)
        _write_text(base_root / "badbase" / "m.py", "def f():\n    return 1\n")
        _write_text(base_root / "badbase" / "test_helpers.py", "X = 1\n")

        def build(case_id: str, rebuild: bool = False) -> dict:
            return build_case(cases / case_id, rebuild=rebuild, base_root=base_root)

        inj_pick = {"file": "pkg/stock.py", "old": "range(len(slots))",
                    "new": "range(len(slots) + 1)"}

        # 1. a normal fix case
        d1 = _make_case(cases, "a_01", _spec("a_01"))
        info = build("a_01")
        buggy = (d1 / "repo" / "pkg" / "stock.py").read_text(encoding="utf-8")
        fixed = (d1 / "fix" / "pkg" / "stock.py").read_text(encoding="utf-8")
        fix_files = sorted(p.relative_to(d1 / "fix").as_posix()
                           for p in (d1 / "fix").rglob("*") if p.is_file())
        check("fix case: repo/ has the injected bug",
              "range(len(slots) + 1)" in buggy and buggy != _BASE_STOCK)
        check("fix case: fix/ holds the original file and nothing else",
              fixed == _BASE_STOCK and fix_files == ["pkg/stock.py"], str(fix_files))
        check("fix case: run.py copied into repo/, base repo untouched",
              (d1 / "repo" / "run.py").is_file()
              and (base_root / "demo" / "pkg" / "stock.py").read_text(encoding="utf-8")
              == _BASE_STOCK)
        check("fix case: summary reports the injected function",
              [h[3] for h in info["injected"]] == ["pick"], str(info["injected"]))
        check("fix case: run.py adds no chunks (5 chunks)", info["chunks"] == 5, str(info))

        # 2-4. injection errors write nothing
        d2 = _make_case(cases, "a_02", _spec("a_02", injections=[
            {"file": "pkg/stock.py", "old": "no such text", "new": "x"}]))
        ok, msg = raises(BuildError, lambda: build("a_02"), "exactly once")
        check("a missing 'old' text is an error", ok, msg)
        check("a failed validation writes nothing",
              not (d2 / "repo").exists() and not (d2 / "fix").exists())
        _make_case(cases, "a_03", _spec("a_03", injections=[
            {"file": "pkg/stock.py", "old": "return", "new": "return None"}]))
        ok, msg = raises(BuildError, lambda: build("a_03"), "exactly once")
        check("an ambiguous 'old' text (several matches) is an error", ok, msg)
        _make_case(cases, "a_04", _spec("a_04", target="pkg/stock.py::total"))
        ok, msg = raises(BuildError, lambda: build("a_04"), "inside the target")
        check("an injection outside the target function is an error", ok, msg)

        # 5-6. two-function negatives
        inj_first = {"file": "pkg/stock.py", "old": "return items[0]", "new": "return items[1]"}
        d5 = _make_case(cases, "a_05", _spec(
            "a_05", drop=("target",), expect="clean_failure", bug_type="two-function",
            difficulty=None, injections=[inj_pick, inj_first]))
        info5 = build("a_05")
        b5 = (d5 / "repo" / "pkg" / "stock.py").read_text(encoding="utf-8")
        check("two-function case: both injections applied and fix/ written",
              "range(len(slots) + 1)" in b5 and "return items[1]" in b5
              and (d5 / "fix" / "pkg" / "stock.py").is_file())
        check("two-function case: reports exactly the two functions",
              sorted(h[3] for h in info5["injected"]) == ["Box.first", "pick"],
              str(info5["injected"]))
        _make_case(cases, "a_06", _spec(
            "a_06", drop=("target",), expect="clean_failure", bug_type="two-function",
            difficulty=None, injections=[
                inj_pick, {"file": "pkg/stock.py", "old": "out = []", "new": "out = [0]"}]))
        ok, msg = raises(BuildError, lambda: build("a_06"), "exactly 2")
        check("two injections in the SAME function are rejected for two-function", ok, msg)

        # 7. rebuild
        ok, msg = raises(BuildError, lambda: build("a_01"), "--rebuild")
        check("rebuilding without --rebuild is refused", ok, msg)
        _write_text(d1 / "truth.json", "{}\n")
        _write_text(d1 / "log.txt", "x\n")
        build("a_01", rebuild=True)
        check("--rebuild deletes only generated files",
              not (d1 / "truth.json").exists() and not (d1 / "log.txt").exists()
              and (d1 / "spec.json").is_file() and (d1 / "run.py").is_file()
              and (d1 / "tests" / "test_pick.py").is_file()
              and (d1 / "repo" / "pkg" / "stock.py").is_file())

        # 8. spec validation
        _make_case(cases, "a_08", _spec("a_08", colour="red"))
        ok, msg = raises(SpecError, lambda: load_spec(cases / "a_08"), "unknown keys")
        check("an unknown spec key is rejected", ok, msg)
        _make_case(cases, "a_09", _spec("other_01"))
        ok, msg = raises(SpecError, lambda: load_spec(cases / "a_09"), "case_id")
        check("a case_id that differs from the folder name is rejected", ok, msg)
        _make_case(cases, "a_10", _spec(
            "a_10", drop=("target",), expect="clean_failure", bug_type="unrelated-log",
            difficulty="L1", injections=[]))
        ok, msg = raises(SpecError, lambda: load_spec(cases / "a_10"), "difficulty")
        check("a negative case with a difficulty is rejected", ok, msg)
        _make_case(cases, "a_11", _spec("a_11", difficulty=None))
        ok, msg = raises(SpecError, lambda: load_spec(cases / "a_11"), "difficulty")
        check("a fix case without a difficulty is rejected", ok, msg)

        # 9. unrelated-log negative
        unrelated = _spec("a_12", drop=("target",), expect="clean_failure",
                          bug_type="unrelated-log", difficulty=None, injections=[])
        d12 = _make_case(cases, "a_12", unrelated, with_inputs=False)
        ok, msg = raises(BuildError, lambda: build("a_12"), "log_source")
        check("an unrelated-log case without log_source/run.py is refused", ok, msg)
        _write_text(d12 / "log_source" / "run.py", "raise SystemExit(1)\n")
        build("a_12")
        check("unrelated-log case: repo/ equals the base repo and there is no fix/",
              (d12 / "repo" / "pkg" / "stock.py").read_text(encoding="utf-8") == _BASE_STOCK
              and not (d12 / "fix").exists())

        # 10-13. more guards
        _make_case(cases, "a_13", _spec("a_13", injections=[
            {"file": "pkg/stock.py", "old": "range(len(slots))", "new": "range(0)"},
            {"file": "pkg/stock.py", "old": "len(slots)", "new": "len(x)"}]))
        ok, msg = raises(BuildError, lambda: build("a_13"), "overlap")
        check("overlapping injections are rejected", ok, msg)
        _make_case(cases, "a_14", _spec("a_14", injections=[
            {"file": "pkg/stock.py", "old": "range(len(slots))", "new": "range(len(slots)"}]))
        ok, msg = raises(BuildError, lambda: build("a_14"), "cannot parse")
        check("an injection that breaks the syntax is caught by the post-check", ok, msg)
        d15 = _make_case(cases, "a_15", _spec("a_15"))
        _write_text(d15 / "run.py", "def go():\n    return 1\n")
        ok, msg = raises(BuildError, lambda: build("a_15"), "module-level")
        check("a run.py that defines a function is rejected", ok, msg)
        _make_case(cases, "a_16", _spec(
            "a_16", base_repo="badbase", target="m.py::f",
            injections=[{"file": "m.py", "old": "return 1", "new": "return 2"}]))
        ok, msg = raises(BuildError, lambda: build("a_16"), "base repos must contain no")
        check("a base repo containing a test file is rejected", ok, msg)

    print("\nBUILD_CASE: ALL CHECKS PASSED" if not failures
          else f"\nBUILD_CASE: FAILED -> {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())