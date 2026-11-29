"""Validate every eval case (Part 1). Standard library only.

Treats cases exactly like hand-written ones: it reads only repo/, tests/, fix/, truth.json,
log.txt (and log_source/ for unrelated-log cases). It never reads spec.json and never calls
the build tools. Shared code: casekit, and make_log's scenario runner (the same code path
that generated log.txt) to regenerate each log.

Per case:   truth.json schema; required files; LF-only files; repo/ parses, has no tests and
            run.py adds no chunks; log.txt is regenerated and compared (canonical form).
Fix cases:  truth chunk exists (function/method); tests FAIL on repo/ and PASS with fix/
            overlaid (same test count); fix/ changes exactly the truth file and only lines
            inside the truth chunk; only the truth function changes content; with the fix
            run.py exits 0 with empty stderr; the difficulty (L1/L2/L3) matches the real log.
Negatives:  unrelated-log -> log regenerated from log_source/, shares no file or function
            name with repo/. two-function -> tests fail on repo/, pass with the full fix,
            and FAIL when only one of the two functions is fixed.
Per base repo: chunk count >= 30, look-alike name pairs, near-duplicate body pairs (the
            pairs are printed), one split per base repo, identical chunk set across cases.
--strict:   also require the planned totals (36 cases ...).

Safety: this EXECUTES each case's tests and run.py (in temp copies). That is acceptable only
because the owner wrote every case. Do not generalize it to arbitrary repositories.

Usage:     python eval/validate_cases.py [-v] [--strict] [case_id ...]
Self-test: python eval/validate_cases.py --selftest
"""
import argparse
import contextlib
import difflib
import io
import json
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
import build_case as bc  # noqa: E402  (constants and a file helper only; spec.json is never read)
import casekit  # noqa: E402
import make_log  # noqa: E402

TRUTH_KEYS = {"case_id", "split", "bug_type", "difficulty", "expect", "chunk_id", "base_repo"}
PLAN = {"total": 36, "fix": 31, "negative": 5, "L1": 12, "L2": 10, "L3": 9,
        "unrelated-log": 3, "two-function": 2, "tuning": 15, "held-out": 21}
TEST_TIMEOUT = 60
SCENARIO_TIMEOUT = 30

_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_TB = "Traceback (most recent call last):"
_FRAME = re.compile(r'^[ \t]*File "([^"]+)", line (\d+), in (.*)$', re.MULTILINE)
_LOG_REF = re.compile(r"^[A-Z]+ ([\w.\-]+\.py):(\d+) ", re.MULTILINE)
_WARN_REF = re.compile(r"^([\w./\-]+\.py):(\d+): \w*Warning:", re.MULTILINE)


@dataclass
class Thresholds:
    min_chunks: int = 30
    name_ratio: float = 0.8
    name_pairs: int = 4
    body_ratio: float = 0.85
    body_pairs: int = 2


class Report:
    def __init__(self, case_id: str):
        self.case_id = case_id
        self.checks: list[tuple[str, bool, str]] = []

    def check(self, name: str, cond, detail="") -> bool:
        ok = bool(cond)
        self.checks.append((name, ok, "" if ok else str(detail)))
        return ok

    def failed(self) -> list[tuple[str, str]]:
        return [(n, d) for n, ok, d in self.checks if not ok]


# ------------------------------------------------------------------- small helpers
def kind(truth: dict) -> str:
    return "fix" if truth["expect"] == "fix" else truth["bug_type"]


def signature(chunks) -> set:
    return {(c.file_path, c.chunk_type, c.qualified_name) for c in chunks}


def changed_chunks(before, after) -> set:
    old = {(c.file_path, c.qualified_name): c.content
           for c in before if c.chunk_type in casekit.FIXABLE_TYPES}
    return {(c.file_path, c.qualified_name) for c in after
            if c.chunk_type in casekit.FIXABLE_TYPES
            and (c.file_path, c.qualified_name) in old
            and old[(c.file_path, c.qualified_name)] != c.content}


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="replace")


def _first_diff(a: str, b: str) -> str:
    la, lb = a.split("\n"), b.split("\n")
    n = next((i for i, (x, y) in enumerate(zip(la, lb)) if x != y), min(len(la), len(lb)))
    x = la[n] if n < len(la) else "<end>"
    y = lb[n] if n < len(lb) else "<end>"
    return f"first difference at line {n + 1}: stored {x!r} vs regenerated {y!r}"


def tests_fail(s: dict) -> bool:
    return s["ran"] >= 1 and not s["ok"] and not s["load_error"] and not s["timed_out"]


def explain(s: dict) -> str:
    return (f"ran={s['ran']} failures={s['failures']} errors={s['errors']} "
            f"load_error={s['load_error']} timed_out={s['timed_out']}")


def run_case_tests(repo_dir: Path, tests_dir: Path) -> dict:
    return casekit.parse_unittest(casekit.run_tests(repo_dir, tests_dir, timeout=TEST_TIMEOUT))


# ---------------------------------------------------------- truth, layout, repo
def load_truth(case_dir: Path, rep: Report):
    path = case_dir / "truth.json"
    if not path.is_file():
        rep.check("truth.json exists", False, "missing")
        return None
    try:
        truth = json.loads(path.read_bytes().decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        rep.check("truth.json is valid JSON", False, str(exc))
        return None
    problems: list[str] = []
    if not isinstance(truth, dict):
        problems.append("must be a JSON object")
    elif set(truth) != TRUTH_KEYS:
        problems.append(f"keys must be {sorted(TRUTH_KEYS)}, got {sorted(truth)}")
    else:
        if truth["case_id"] != case_dir.name:
            problems.append(f"case_id {truth['case_id']!r} must equal the folder name")
        if truth["split"] not in bc.SPLITS:
            problems.append(f"split must be one of {bc.SPLITS}")
        if not (isinstance(truth["base_repo"], str) and _NAME.match(truth["base_repo"])):
            problems.append("base_repo must be a lowercase identifier")
        if truth["expect"] == "fix":
            if truth["bug_type"] not in bc.BUG_TYPES:
                problems.append(f"bug_type must be one of {bc.BUG_TYPES} for a fix case")
            if truth["difficulty"] not in bc.DIFFICULTIES:
                problems.append(f"difficulty must be one of {bc.DIFFICULTIES} for a fix case")
            if not (isinstance(truth["chunk_id"], str) and truth["chunk_id"]):
                problems.append("chunk_id must be a non-empty string for a fix case")
        elif truth["expect"] == "clean_failure":
            if truth["bug_type"] not in bc.NEG_TYPES:
                problems.append(f"bug_type must be one of {bc.NEG_TYPES} for a negative case")
            if truth["difficulty"] is not None:
                problems.append("difficulty must be null for a negative case")
            if truth["chunk_id"] is not None:
                problems.append("chunk_id must be null for a negative case")
        else:
            problems.append(f"expect must be one of {bc.EXPECTS}")
    if not rep.check("truth.json matches the schema", not problems, "; ".join(problems)):
        return None
    return truth


def check_layout(case_dir: Path, k: str, rep: Report) -> bool:
    missing, extra = [], []
    needed = ["repo", "log.txt"]
    if k == "unrelated-log":
        needed.append("log_source/run.py")
        if (case_dir / "fix").exists():
            extra.append("fix/ must not exist for an unrelated-log case")
    else:
        needed += ["repo/run.py", "tests", "fix"]
    missing = [n for n in needed if not (case_dir / n).exists()]
    if k != "unrelated-log" and not missing:
        if not list((case_dir / "tests").glob("test*.py")):
            missing.append("tests/test*.py")
        if not list((case_dir / "fix").rglob("*.py")):
            missing.append("fix/**/*.py")
    return rep.check("required files and folders exist", not missing and not extra,
                     f"missing: {missing}; unexpected: {extra}")


def check_lf(case_dir: Path, rep: Report) -> None:
    bad = []
    for p in sorted(case_dir.rglob("*")):
        if (p.is_file() and "__pycache__" not in p.parts
                and p.suffix in (".py", ".json", ".txt") and b"\r" in p.read_bytes()):
            bad.append(p.relative_to(case_dir).as_posix())
    rep.check("all case files are LF-only (no CR characters)", not bad, f"files with CR: {bad}")


def check_repo(case_dir: Path, rep: Report):
    repo = case_dir / "repo"
    ingested = casekit.load_chunks(repo)
    rep.check("repo/ has no file the chunker skips", not ingested.skipped,
              [(s.file_path, s.reason) for s in ingested.skipped])
    stray = []
    for p in repo.rglob("*"):
        if "__pycache__" in p.parts:
            continue
        if p.is_dir() and p.name in ("test", "tests"):
            stray.append(p.relative_to(repo).as_posix())
        if p.is_file() and p.suffix == ".py" and (p.name.startswith("test")
                                                  or p.name.endswith("_test.py")):
            stray.append(p.relative_to(repo).as_posix())
    rep.check("repo/ contains no tests", not stray, f"found: {stray}")
    rep.check("run.py adds no chunks", not any(c.file_path == "run.py" for c in ingested.chunks))
    return ingested


# ----------------------------------------------------------------- fix analysis
def diff_ops(buggy_text: str, fixed_text: str):
    a, b = buggy_text.split("\n"), fixed_text.split("\n")
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return a, b, [op for op in matcher.get_opcodes() if op[0] != "equal"]


def owner_of(op, in_file: list):
    """The function/method chunk (buggy-repo coordinates) containing this change, or None."""
    tag, i1, i2, _, _ = op
    for c in in_file:
        if tag == "insert":
            if c.start_line <= i1 <= c.end_line:
                return c
        elif c.start_line <= i1 + 1 and i2 <= c.end_line:
            return c
    return None


@dataclass
class FixAnalysis:
    fix_files: list
    files: dict      # rel -> (buggy_lines, fixed_lines, [(opcode, chunk_id or None), ...])
    groups: dict     # chunk_id -> buggy chunk touched by the fix
    problems: list


def analyze_fix(case_dir: Path, chunks: list) -> FixAnalysis:
    repo, fix = case_dir / "repo", case_dir / "fix"
    fix_files = sorted(p.relative_to(fix).as_posix() for p in fix.rglob("*")
                       if p.is_file() and "__pycache__" not in p.parts)
    fixable = [c for c in chunks if c.chunk_type in casekit.FIXABLE_TYPES]
    result = FixAnalysis(fix_files, {}, {}, [])
    for rel in fix_files:
        if not rel.endswith(".py"):
            result.problems.append(f"fix/{rel} is not a .py file")
            continue
        if not (repo / rel).is_file():
            result.problems.append(f"fix/{rel} has no counterpart in repo/")
            continue
        a, b, ops = diff_ops(_read(repo / rel), _read(fix / rel))
        if not ops:
            result.problems.append(f"fix/{rel} is identical to repo/{rel}")
            continue
        in_file = [c for c in fixable if c.file_path == rel]
        tagged = []
        for op in ops:
            owner = owner_of(op, in_file)
            if owner is None:
                result.problems.append(
                    f"fix/{rel}: the change at repo lines {op[1] + 1}-{max(op[2], op[1] + 1)} "
                    "is outside any function or method")
            else:
                result.groups[owner.chunk_id] = owner
            tagged.append((op, owner.chunk_id if owner else None))
        result.files[rel] = (a, b, tagged)
    return result


def apply_selected(a: list, b: list, tagged: list, include: set) -> str:
    """Rebuild a file from the buggy lines, taking the fixed lines only for changes whose
    owning chunk_id is in `include`."""
    out: list[str] = []
    pos = 0
    for (_, i1, i2, j1, j2), cid in tagged:
        out.extend(a[pos:i1])
        out.extend(b[j1:j2] if cid in include else a[i1:i2])
        pos = i2
    out.extend(a[pos:])
    return "\n".join(out)


# ----------------------------------------------------------------------- logs
def analyze_log(text: str) -> dict:
    frames = [(m.group(1), m.group(3).strip()) for m in _FRAME.finditer(text)]
    refs = [m.group(1) for m in _LOG_REF.finditer(text)]
    refs += [m.group(1) for m in _WARN_REF.finditer(text)]
    return {"traceback": _TB in text, "frames": frames, "refs": refs}


def check_log(case_dir: Path, subdir: str, rep: Report) -> str:
    stored = _read(case_dir / "log.txt")
    left = casekit.leftover_absolute_paths(stored)
    rep.check("log.txt is not empty and holds no absolute paths", stored.strip() != "" and not left,
              f"absolute paths: {left}")
    try:
        regenerated, _ = make_log._run_once(case_dir, subdir, SCENARIO_TIMEOUT)
    except make_log.LogError as exc:
        rep.check("the scenario can be re-run to regenerate the log", False, str(exc))
        return stored
    a, b = casekit.canonical_form(stored), casekit.canonical_form(regenerated)
    rep.check("log.txt equals the log regenerated by re-running the scenario (canonical form)",
              a == b, _first_diff(a, b))
    return stored


def check_difficulty(truth: dict, chunk, log_text: str, rep: Report) -> None:
    info = analyze_log(log_text)
    key = (chunk.file_path, chunk.name)
    level = truth["difficulty"]
    if level == "L1":
        rep.check("L1: the traceback has a frame inside the truth function",
                  info["traceback"] and key in info["frames"], f"frames: {info['frames']}")
    elif level == "L2":
        named = re.search(r"\b" + re.escape(chunk.name) + r"\b", log_text) is not None
        names_file = any(r in (chunk.file_path, Path(chunk.file_path).name) for r in info["refs"])
        rep.check("L2: no traceback and no frames", not info["traceback"] and not info["frames"],
                  f"traceback={info['traceback']} frames={info['frames']}")
        rep.check("L2: the log names the truth file (file:line)", names_file,
                  f"file references: {info['refs']}")
        rep.check("L2: the truth function name does not appear in the log", not named)
    else:
        rep.check("L3: the log has a traceback", info["traceback"] and bool(info["frames"]))
        rep.check("L3: the truth function is not in the traceback", key not in info["frames"],
                  f"frames: {info['frames']}")


def check_unrelated(case_dir: Path, ingested, log_text: str, rep: Report) -> None:
    info = analyze_log(log_text)
    repo = case_dir / "repo"
    repo_py = {p.relative_to(repo).as_posix() for p in repo.rglob("*.py")
               if "__pycache__" not in p.parts}
    names = {c.name for c in ingested.chunks}
    shared_files = sorted({f for f, _ in info["frames"] if f in repo_py})
    shared_funcs = sorted({fn for _, fn in info["frames"] if fn in names})
    rep.check("unrelated log: no frame file exists in repo/", not shared_files,
              f"shared files: {shared_files}")
    rep.check("unrelated log: no frame function has the name of a repo function",
              not shared_funcs, f"shared function names: {shared_funcs}")


# ------------------------------------------------------------------ one case
def _validate_case(case_dir: Path, rep: Report, meta: dict) -> None:
    truth = load_truth(case_dir, rep)
    if truth is None:
        return
    meta["truth"] = truth
    k = kind(truth)
    if not check_layout(case_dir, k, rep):
        return
    check_lf(case_dir, rep)
    ingested = check_repo(case_dir, rep)
    meta["chunks"] = ingested.chunks
    meta["sig"] = signature(ingested.chunks)
    if ingested.skipped:
        return

    if k == "unrelated-log":
        stored = check_log(case_dir, "log_source", rep)
        check_unrelated(case_dir, ingested, stored, rep)
        return

    chunk = None
    if k == "fix":
        chunk = next((c for c in ingested.chunks if c.chunk_id == truth["chunk_id"]), None)
        if not rep.check("truth chunk_id exists in repo/ and is a function or method",
                         chunk is not None and chunk.chunk_type in casekit.FIXABLE_TYPES,
                         f"chunk_id={truth['chunk_id']!r}"):
            chunk = None

    analysis = analyze_fix(case_dir, ingested.chunks)
    expected = None
    if k == "fix":
        if chunk is not None:
            rep.check("fix/ changes exactly one file, the truth file",
                      analysis.fix_files == [chunk.file_path], f"fix files: {analysis.fix_files}")
            rep.check("every change in fix/ lies inside the truth chunk",
                      set(analysis.groups) == {chunk.chunk_id} and not analysis.problems,
                      "; ".join(analysis.problems) or f"chunks touched: {sorted(analysis.groups)}")
            expected = {(chunk.file_path, chunk.qualified_name)}
    else:
        rep.check("two-function: the fix spans exactly 2 functions",
                  len(analysis.groups) == 2 and not analysis.problems,
                  "; ".join(analysis.problems) or f"chunks touched: {sorted(analysis.groups)}")
        expected = {(c.file_path, c.qualified_name) for c in analysis.groups.values()}

    with casekit.temp_case(case_dir) as copy_dir:
        repo, tests = copy_dir / "repo", copy_dir / "tests"
        bug = run_case_tests(repo, tests)
        rep.check("tests fail on the buggy repo", tests_fail(bug), explain(bug))
        casekit.overlay(copy_dir / "fix", repo)
        fixed = run_case_tests(repo, tests)
        rep.check("tests pass with the reference fix", fixed["ok"], explain(fixed))
        rep.check("the same number of tests run before and after the fix",
                  bug["ran"] == fixed["ran"], f"{bug['ran']} before vs {fixed['ran']} after")
        after = casekit.load_chunks(repo)
        rep.check("the fixed repo still parses and keeps the same functions",
                  not after.skipped and signature(after.chunks) == meta["sig"],
                  f"skipped={[s.file_path for s in after.skipped]}")
        if expected is not None:
            got = changed_chunks(ingested.chunks, after.chunks)
            rep.check("only the intended function(s) change content with the fix",
                      got == expected, f"changed {sorted(got)}, expected {sorted(expected)}")
        scenario = casekit.run_scenario(repo, timeout=SCENARIO_TIMEOUT)
        rep.check("with the fix the scenario runs clean (exit 0, empty stderr)",
                  scenario.returncode == 0 and scenario.stderr == "" and not scenario.timed_out,
                  f"exit={scenario.returncode} timed_out={scenario.timed_out} "
                  f"stderr={scenario.stderr[:200]!r}")

    if k == "two-function":
        for cid, c in sorted(analysis.groups.items()):
            with casekit.temp_case(case_dir) as variant:
                for rel, (a, b, tagged) in analysis.files.items():
                    bc._write_text(variant / "repo" / rel, apply_selected(a, b, tagged, {cid}))
                summary = run_case_tests(variant / "repo", variant / "tests")
            rep.check(f"two-function: fixing only {c.qualified_name} still fails the tests",
                      tests_fail(summary), explain(summary))

    stored = check_log(case_dir, "repo", rep)
    if k == "fix" and chunk is not None:
        check_difficulty(truth, chunk, stored, rep)


def validate_case(case_dir):
    case_dir = Path(case_dir)
    rep = Report(case_dir.name)
    meta = {"truth": None, "chunks": [], "sig": None}
    try:
        _validate_case(case_dir, rep, meta)
    except Exception as exc:  # one broken case must not stop the others
        rep.check("the validator ran without an unexpected error", False,
                  f"{type(exc).__name__}: {exc}")
    return rep, meta


# ----------------------------------------------------------- per base repo
def find_lookalikes(chunks, th: Thresholds):
    """Pairs of function/method chunks with similar names or near-duplicate bodies."""
    fixable = [c for c in chunks if c.chunk_type in casekit.FIXABLE_TYPES]
    name_pairs, body_pairs = [], []
    for i in range(len(fixable)):
        for j in range(i + 1, len(fixable)):
            a, b = fixable[i], fixable[j]
            ratio = difflib.SequenceMatcher(None, a.name, b.name).ratio()
            if ratio >= th.name_ratio:
                name_pairs.append((ratio, a.qualified_name, b.qualified_name))
            sm = difflib.SequenceMatcher(None, a.content, b.content, autojunk=False)
            if (sm.real_quick_ratio() >= th.body_ratio and sm.quick_ratio() >= th.body_ratio
                    and sm.ratio() >= th.body_ratio):
                body_pairs.append((sm.ratio(), a.qualified_name, b.qualified_name))
    name_pairs.sort(key=lambda p: (-p[0], p[1], p[2]))
    body_pairs.sort(key=lambda p: (-p[0], p[1], p[2]))
    return name_pairs, body_pairs


def analyze_repos(metas: dict, th: Thresholds, quiet: bool = False) -> list:
    problems: list[str] = []
    by_repo: dict[str, list[str]] = {}
    for cid, meta in metas.items():
        if meta["truth"] and meta["chunks"]:
            by_repo.setdefault(meta["truth"]["base_repo"], []).append(cid)
    for name, ids in sorted(by_repo.items()):
        ids.sort()
        first = metas[ids[0]]
        chunks = first["chunks"]
        fixable = [c for c in chunks if c.chunk_type in casekit.FIXABLE_TYPES]
        splits = sorted({metas[i]["truth"]["split"] for i in ids})
        name_pairs, body_pairs = find_lookalikes(chunks, th)
        if len(chunks) < th.min_chunks:
            problems.append(f"base repo '{name}' has {len(chunks)} chunks, below the minimum "
                            f"{th.min_chunks}")
        if len(name_pairs) < th.name_pairs:
            problems.append(f"base repo '{name}' has {len(name_pairs)} look-alike name pairs "
                            f"(>= {th.name_ratio}), below the minimum {th.name_pairs}")
        if len(body_pairs) < th.body_pairs:
            problems.append(f"base repo '{name}' has {len(body_pairs)} near-duplicate body pairs "
                            f"(>= {th.body_ratio}), below the minimum {th.body_pairs}")
        if len(splits) > 1:
            problems.append(f"base repo '{name}' is used in more than one split: {splits}")
        differing = [i for i in ids if metas[i]["sig"] != first["sig"]]
        if differing:
            problems.append(f"base repo '{name}': cases {differing} were built from different "
                            f"versions of the base repo than {ids[0]}")
        if quiet:
            continue
        print(f"Base repo '{name}': {len(chunks)} chunks ({len(fixable)} function/method), "
              f"{len(ids)} case(s), split: {', '.join(splits)}")
        for label, pairs, ratio in (("look-alike names", name_pairs, th.name_ratio),
                                    ("near-duplicate bodies", body_pairs, th.body_ratio)):
            print(f"  {label} (similarity >= {ratio}): {len(pairs)} pair(s)")
            for r, x, y in pairs[:15]:
                print(f"    {r:.2f}  {x}  ~  {y}")
            if len(pairs) > 15:
                print(f"    ... and {len(pairs) - 15} more")
    return problems


def summarize(metas: dict, strict: bool, quiet: bool = False) -> list:
    truths = [m["truth"] for m in metas.values() if m["truth"]]
    negative = [t for t in truths if t["expect"] == "clean_failure"]
    got = {
        "total": len(metas),
        "fix": sum(1 for t in truths if t["expect"] == "fix"),
        "negative": len(negative),
        "L1": sum(1 for t in truths if t["difficulty"] == "L1"),
        "L2": sum(1 for t in truths if t["difficulty"] == "L2"),
        "L3": sum(1 for t in truths if t["difficulty"] == "L3"),
        "unrelated-log": sum(1 for t in negative if t["bug_type"] == "unrelated-log"),
        "two-function": sum(1 for t in negative if t["bug_type"] == "two-function"),
        "tuning": sum(1 for t in truths if t["split"] == "tuning"),
        "held-out": sum(1 for t in truths if t["split"] == "held-out"),
    }
    if not quiet:
        print("Summary: " + ", ".join(f"{k}={v}" for k, v in got.items()))
    if not strict:
        return []
    return [f"--strict: {k} expected {v}, found {got[k]}" for k, v in PLAN.items() if got[k] != v]


# ------------------------------------------------------------------ all cases
def validate_all(cases_dir, ids=None, th=None, strict=False, verbose=False) -> int:
    th = th or Thresholds()
    cases_dir = Path(cases_dir)
    if not cases_dir.is_dir():
        print(f"VALIDATE_CASES: FAILED -> {cases_dir} does not exist")
        return 1
    all_ids = sorted(p.name for p in cases_dir.iterdir()
                     if p.is_dir() and not p.name.startswith((".", "_")))
    if ids:
        unknown = [i for i in ids if i not in all_ids]
        if unknown:
            print(f"VALIDATE_CASES: FAILED -> unknown case ids: {unknown}")
            return 1
        if strict:
            print("VALIDATE_CASES: FAILED -> --strict validates all cases; do not pass case ids")
            return 1
    selected = list(ids) if ids else all_ids
    if not selected:
        print("VALIDATE_CASES: FAILED -> no cases found")
        return 1

    print(f"Validating {len(selected)} case(s) in {cases_dir}\n", flush=True)
    metas: dict[str, dict] = {}
    n_failed = 0
    for cid in selected:
        rep, meta = validate_case(cases_dir / cid)
        metas[cid] = meta
        truth = meta["truth"]
        label = "?" if not truth else f"{kind(truth)} {truth['difficulty'] or '-'} {truth['split']}"
        failed = rep.failed()
        n_failed += len(failed)
        if failed:
            print(f"[FAIL] {cid}  ({label})  {len(failed)} of {len(rep.checks)} checks failed",
                  flush=True)
            for name, detail in failed:
                print(f"       - {name}" + (f": {detail}" if detail else ""), flush=True)
        else:
            print(f"[PASS] {cid}  ({label})  {len(rep.checks)} checks", flush=True)
        if verbose:
            for name, ok, _ in rep.checks:
                print(f"         {'ok  ' if ok else 'FAIL'} {name}")

    print()
    repo_problems = analyze_repos(metas, th)
    repo_problems += summarize(metas, strict)
    for problem in repo_problems:
        print(f"[FAIL] {problem}")
    total = n_failed + len(repo_problems)
    print("\nVALIDATE_CASES: ALL CHECKS PASSED" if total == 0
          else f"\nVALIDATE_CASES: FAILED -> {total} problem(s)")
    return 0 if total == 0 else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Validate the eval cases in eval/cases.")
    ap.add_argument("case_ids", nargs="*", help="validate only these cases (default: all)")
    ap.add_argument("-v", "--verbose", action="store_true", help="list every check per case")
    ap.add_argument("--strict", action="store_true",
                    help="also require the planned totals (36 cases: 31 fix, 5 negative, "
                         "15 tuning, 21 held-out)")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    return validate_all(casekit.CASES_DIR, args.case_ids or None,
                        strict=args.strict, verbose=args.verbose)


# -------------------------------------------------------------------- self-test
_TEST_PICK = ("import unittest\n\nfrom pkg.stock import pick\n\n\n"
              "class T(unittest.TestCase):\n    def test_pick(self):\n"
              "        self.assertEqual(pick([1, 2]), [1, 2])\n")
_TEST_BOTH = ("import unittest\n\nfrom pkg.stock import Box, pick\n\n\n"
              "class T(unittest.TestCase):\n"
              "    def test_pick(self):\n        self.assertEqual(pick([1, 2]), [1, 2])\n\n"
              "    def test_first(self):\n        self.assertEqual(Box().first([5, 6]), 5)\n")
_TEST_TRIVIAL = ("import unittest\n\n\nclass T(unittest.TestCase):\n"
                 "    def test_ok(self):\n        self.assertTrue(True)\n")


def _clone(cases: Path, src: str, dst: str, **truth_changes) -> Path:
    d = cases / dst
    shutil.copytree(cases / src, d, ignore=shutil.ignore_patterns("__pycache__"))
    truth = json.loads((d / "truth.json").read_text(encoding="utf-8"))
    truth["case_id"] = dst
    truth.update(truth_changes)
    (d / "truth.json").write_bytes((json.dumps(truth, indent=2) + "\n").encode("utf-8"))
    return d


def _meta_for(d: Path) -> dict:
    ingested = casekit.load_chunks(d / "repo")
    return {"truth": json.loads((d / "truth.json").read_text(encoding="utf-8")),
            "chunks": ingested.chunks, "sig": signature(ingested.chunks)}


def _selftest() -> int:
    import make_truth

    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(f"[{'PASS' if cond else 'FAIL'}] {name}"
              + (f"\n       {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    def fails(rep: Report, needle: str) -> bool:
        return any(needle in name for name, _ in rep.failed())

    th_small = Thresholds(min_chunks=5, name_pairs=0, body_pairs=0)
    inj_pick = {"file": "pkg/stock.py", "old": "range(len(slots))", "new": "range(len(slots) + 1)"}
    inj_first = {"file": "pkg/stock.py", "old": "return items[0]", "new": "return items[1]"}

    with tempfile.TemporaryDirectory(prefix="validate_cases_selftest_",
                                     ignore_cleanup_errors=True) as td:
        tmp = Path(td)
        base_root, cases = tmp / "base", tmp / "cases"
        bc._write_text(base_root / "demo" / "pkg" / "stock.py", bc._BASE_STOCK)

        def finish(d: Path) -> Path:
            bc.build_case(d, base_root=base_root)
            make_truth.write_truth(d)
            make_log.write_log(d)
            return d

        def make_case(case_id: str, tests: str = _TEST_PICK, **spec_over) -> Path:
            d = bc._make_case(cases, case_id, bc._spec(case_id, **spec_over))
            bc._write_text(d / "tests" / "test_pick.py", tests)
            return finish(d)

        def make_unrelated(case_id: str, run_py: str) -> Path:
            d = bc._make_case(cases, case_id, bc._spec(
                case_id, drop=("target",), expect="clean_failure", bug_type="unrelated-log",
                difficulty=None, injections=[]), with_inputs=False)
            bc._write_text(d / "log_source" / "run.py", run_py)
            return finish(d)

        # 1. a correct fix case passes everything
        good = make_case("g_01")
        rep, _ = validate_case(good)
        check("a correct fix case passes every check", not rep.failed(), str(rep.failed()))

        # 2-12. break one thing at a time; the matching check must fail
        def broken(new_id: str, edit=None, **truth_changes) -> Report:
            d = _clone(cases, "g_01", new_id, **truth_changes)
            if edit:
                edit(d)
            return validate_case(d)[0]

        r = broken("m_01", lambda d: bc._write_text(d / "tests" / "test_pick.py", _TEST_TRIVIAL))
        check("tests that pass on the buggy repo are caught", fails(r, "tests fail on the buggy repo"),
              str(r.failed()))
        r = broken("m_02", lambda d: bc._write_text(
            d / "tests" / "test_pick.py", _TEST_PICK.replace("), [1, 2])", "), [9])")))
        check("tests that still fail with the fix are caught",
              fails(r, "tests pass with the reference fix"), str(r.failed()))
        r = broken("m_03", lambda d: bc._write_text(
            d / "fix" / "pkg" / "stock.py",
            _read(d / "fix" / "pkg" / "stock.py").replace("return sum(items)",
                                                          "return sum(items) + 0")))
        check("a fix that touches another function is caught",
              fails(r, "every change in fix/ lies inside the truth chunk"), str(r.failed()))
        r = broken("m_04", chunk_id="pkg/stock.py::pick@2")
        check("a truth chunk_id that does not exist is caught",
              fails(r, "truth chunk_id exists in repo/"), str(r.failed()))
        r = broken("m_05", lambda d: bc._write_text(
            d / "log.txt", _read(d / "log.txt").replace("IndexError", "KeyError")))
        check("a stale log.txt is caught",
              fails(r, "log.txt equals the log regenerated"), str(r.failed()))
        r = broken("m_06", difficulty="L2")
        check("an L1 case labelled L2 is caught", fails(r, "L2: no traceback and no frames"),
              str(r.failed()))
        r = broken("m_07", difficulty="L3")
        check("an L1 case labelled L3 is caught",
              fails(r, "L3: the truth function is not in the traceback"), str(r.failed()))
        r = broken("m_08", lambda d: bc._write_text(
            d / "repo" / "run.py",
            "import sys\nfrom pkg.stock import pick\nprint(pick([1, 2]))\n"
            'print("noise", file=sys.stderr)\n'))
        check("a scenario that is not clean with the fix is caught",
              fails(r, "with the fix the scenario runs clean"), str(r.failed()))
        r = broken("m_09", lambda d: (d / "tests" / "test_pick.py").write_bytes(
            _TEST_PICK.replace("\n", "\r\n").encode("utf-8")))
        check("CR characters in a case file are caught", fails(r, "all case files are LF-only"),
              str(r.failed()))
        r = broken("m_10", lambda d: (d / "log.txt").unlink())
        check("a missing log.txt is caught", fails(r, "required files and folders exist"),
              str(r.failed()))
        r = broken("m_11", split="dev")
        check("an invalid truth.json is caught", fails(r, "truth.json matches the schema"),
              str(r.failed()))

        # 13-14. two-function negative
        two = make_case("t_01", tests=_TEST_BOTH, drop=("target",), expect="clean_failure",
                        bug_type="two-function", difficulty=None, injections=[inj_pick, inj_first])
        rep2, _ = validate_case(two)
        check("a correct two-function negative passes every check", not rep2.failed(),
              str(rep2.failed()))
        weak = _clone(cases, "t_01", "t_02")
        bc._write_text(weak / "tests" / "test_pick.py", _TEST_PICK)
        r = validate_case(weak)[0]
        check("tests that one function's fix alone can satisfy are caught",
              fails(r, "fixing only pick"), str(r.failed()))

        # 15-16. unrelated-log negatives
        un = make_unrelated("u_01", 'data = {}\nprint(data["x"])\n')
        rep3, _ = validate_case(un)
        check("a correct unrelated-log negative passes every check", not rep3.failed(),
              str(rep3.failed()))
        un2 = make_unrelated("u_02", 'def pick(d):\n    return d["x"]\n\n\npick({})\n')
        r = validate_case(un2)[0]
        check("an unrelated log that shares a function name with the repo is caught",
              fails(r, "no frame function has the name of a repo function"), str(r.failed()))

        # 17-20. per-repo checks
        mini = tmp / "mini"
        bc._write_text(mini / "m.py",
                       "def get_item(x):\n    return x + 1\n\n\n"
                       "def get_items(x):\n    return x + 1\n\n\n"
                       "def other(a, b, c):\n    return a * b - c\n")
        names, bodies = find_lookalikes(casekit.load_chunks(mini).chunks, Thresholds())
        check("find_lookalikes finds the similar name pair and the duplicate body pair",
              len(names) == 1 and len(bodies) == 1, f"names={names} bodies={bodies}")
        problems = analyze_repos({"g_01": _meta_for(good)}, Thresholds(), quiet=True)
        check("a base repo below 30 chunks is caught",
              any("below the minimum 30" in p for p in problems), str(problems))
        held = _clone(cases, "g_01", "s_01", split="held-out")
        problems = analyze_repos({"g_01": _meta_for(good), "s_01": _meta_for(held)},
                                 th_small, quiet=True)
        check("one base repo used in two splits is caught",
              any("more than one split" in p for p in problems), str(problems))
        drift = _clone(cases, "g_01", "s_02")
        with open(drift / "repo" / "pkg" / "stock.py", "ab") as handle:
            handle.write(b"\n\ndef extra():\n    return 0\n")
        problems = analyze_repos({"g_01": _meta_for(good), "s_02": _meta_for(drift)},
                                 th_small, quiet=True)
        check("cases built from different versions of a base repo are caught",
              any("different versions" in p for p in problems), str(problems))

        # 21-24. validate_all
        cases2 = tmp / "cases2"
        shutil.copytree(good, cases2 / "g_01", ignore=shutil.ignore_patterns("__pycache__"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code_ok = validate_all(cases2, th=th_small)
            code_strict = validate_all(cases2, th=th_small, strict=True)
            code_bad = validate_all(cases, ids=["m_05"], th=th_small)
            code_unknown = validate_all(cases, ids=["nope"], th=th_small)
        check("validate_all passes a valid cases folder", code_ok == 0, buf.getvalue()[-600:])
        check("--strict fails when the planned totals are not met", code_strict == 1)
        check("validate_all returns 1 when a selected case fails", code_bad == 1)
        check("validate_all returns 1 for an unknown case id", code_unknown == 1)

    print("\nVALIDATE_SELFTEST: ALL CHECKS PASSED" if not failures
          else f"\nVALIDATE_SELFTEST: FAILED -> {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())