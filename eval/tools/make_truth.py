"""Write truth.json for one built eval case (Part 1). Standard library only.

Reads spec.json and the generated repo/ (run build_case.py first) and writes
<case>/truth.json:
  {"case_id", "split", "bug_type", "difficulty", "expect", "chunk_id", "base_repo"}
chunk_id is computed with the project's real chunker on repo/ (the BUGGY repo, which is
what the agent will index), never typed by hand. It is null for clean_failure cases.

Usage:     python eval/tools/make_truth.py <case_id> [--force]
Self-test: python eval/tools/make_truth.py --selftest
"""
import argparse
import json
import sys
import tempfile
from pathlib import Path

import build_case as bc
import casekit


class TruthError(Exception):
    """truth.json cannot be produced."""


def build_truth(case_dir) -> dict:
    case_dir = Path(case_dir)
    spec = bc.load_spec(case_dir)
    repo_dir = case_dir / "repo"
    if not repo_dir.is_dir():
        raise TruthError(f"{repo_dir} not found; run build_case.py {case_dir.name} first")

    chunk_id = None
    if spec["expect"] == "fix":
        file_part, qualified = spec["target"].split("::")
        ingested = casekit.load_chunks(repo_dir)
        if ingested.skipped:
            raise TruthError("repo/ has files the chunker skips: "
                             f"{[(s.file_path, s.reason) for s in ingested.skipped]}")
        try:
            chunk = casekit.find_chunk(ingested.chunks, file_part, qualified)
        except LookupError as exc:
            raise TruthError(str(exc)) from exc
        if chunk.chunk_type not in casekit.FIXABLE_TYPES:
            raise TruthError(f"target {chunk.chunk_id} is a {chunk.chunk_type} chunk; "
                             "only function or method chunks can be fixed")
        if not (case_dir / "fix" / file_part).is_file():
            raise TruthError(f"fix/{file_part} not found; run build_case.py "
                             f"{case_dir.name} first")
        chunk_id = chunk.chunk_id

    return {
        "case_id": spec["case_id"],
        "split": spec["split"],
        "bug_type": spec["bug_type"],
        "difficulty": spec["difficulty"],
        "expect": spec["expect"],
        "chunk_id": chunk_id,
        "base_repo": spec["base_repo"],
    }


def render(truth: dict) -> bytes:
    return (json.dumps(truth, indent=2) + "\n").encode("utf-8")


def write_truth(case_dir, force: bool = False) -> str:
    """Returns "written" or "unchanged". Replaces only <case>/truth.json."""
    case_dir = Path(case_dir)
    data = render(build_truth(case_dir))
    path = case_dir / "truth.json"
    if path.exists():
        if path.read_bytes() == data:
            return "unchanged"
        if not force:
            raise TruthError("truth.json already exists and differs from the new content; "
                             "pass --force to overwrite it (only truth.json is replaced)")
    path.write_bytes(data)
    return "written"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Write truth.json for one built eval case.")
    ap.add_argument("case_id", nargs="?")
    ap.add_argument("--force", action="store_true",
                    help="overwrite an existing truth.json whose content differs")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    if not args.case_id:
        ap.error("case_id is required (or use --selftest)")
    case_dir = casekit.CASES_DIR / args.case_id
    if not case_dir.is_dir():
        print(f"TRUTH FAILED: {case_dir} does not exist")
        return 1
    try:
        status = write_truth(case_dir, force=args.force)
    except (bc.SpecError, TruthError) as exc:
        print(f"TRUTH FAILED: {exc}")
        return 1
    print((case_dir / "truth.json").read_text(encoding="utf-8"), end="")
    print(f"truth.json {status}")
    print(f"TRUTH OK: {args.case_id}")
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
        except (bc.SpecError, TruthError) as exc:
            return needle in str(exc), str(exc)
        return False, "no exception was raised"

    inj_pick = {"file": "pkg/stock.py", "old": "range(len(slots))",
                "new": "range(len(slots) + 1)"}
    inj_first = {"file": "pkg/stock.py", "old": "return items[0]", "new": "return items[1]"}

    with tempfile.TemporaryDirectory(prefix="make_truth_selftest_",
                                     ignore_cleanup_errors=True) as td:
        tmp = Path(td)
        base_root, cases = tmp / "base", tmp / "cases"
        bc._write_text(base_root / "demo" / "pkg" / "stock.py", bc._BASE_STOCK)

        def build(case_id: str) -> None:
            bc.build_case(cases / case_id, base_root=base_root)

        # 1-3. a function target
        d1 = bc._make_case(cases, "a_01", bc._spec("a_01"))
        build("a_01")
        expected = {"case_id": "a_01", "split": "tuning", "bug_type": "off-by-one",
                    "difficulty": "L1", "expect": "fix", "chunk_id": "pkg/stock.py::pick@1",
                    "base_repo": "demo"}
        truth = build_truth(d1)
        check("fix case: approved schema, chunk_id from the real chunker",
              truth == expected and list(truth) == list(expected), str(truth))
        status = write_truth(d1)
        raw = (d1 / "truth.json").read_bytes()
        check("truth.json is LF-only UTF-8 and round-trips",
              status == "written" and b"\r" not in raw and raw.endswith(b"\n")
              and json.loads(raw) == expected and list(json.loads(raw)) == list(expected))
        check("writing the same truth again is a no-op", write_truth(d1) == "unchanged")

        # 4. a method target
        d2 = bc._make_case(cases, "a_02", bc._spec(
            "a_02", target="pkg/stock.py::Box.first", bug_type="missing-none-check",
            difficulty="L3", injections=[inj_first]))
        build("a_02")
        got = build_truth(d2)["chunk_id"]
        check("method target: chunk_id has Class.method and its start line",
              got == "pkg/stock.py::Box.first@16", str(got))

        # 5-6. negatives have a null chunk_id
        d3 = bc._make_case(cases, "a_03", bc._spec(
            "a_03", drop=("target",), expect="clean_failure", bug_type="two-function",
            difficulty=None, injections=[inj_pick, inj_first]))
        build("a_03")
        t3 = build_truth(d3)
        check("two-function negative: chunk_id and difficulty are null",
              t3["chunk_id"] is None and t3["difficulty"] is None
              and t3["expect"] == "clean_failure" and t3["bug_type"] == "two-function", str(t3))
        d4 = bc._make_case(cases, "a_04", bc._spec(
            "a_04", drop=("target",), expect="clean_failure", bug_type="unrelated-log",
            difficulty=None, injections=[]), with_inputs=False)
        bc._write_text(d4 / "log_source" / "run.py", "raise SystemExit(1)\n")
        build("a_04")
        t4 = build_truth(d4)
        check("unrelated-log negative: chunk_id is null",
              t4["chunk_id"] is None and t4["bug_type"] == "unrelated-log", str(t4))

        # 7. unbuilt case
        d5 = bc._make_case(cases, "a_05", bc._spec("a_05"))
        ok, msg = raises(lambda: build_truth(d5), "build_case.py")
        check("an unbuilt case is refused", ok, msg)

        # 8-9. --force
        (d1 / "truth.json").write_bytes(b"{}\n")
        ok, msg = raises(lambda: write_truth(d1), "--force")
        check("a different existing truth.json is not overwritten without --force",
              ok and (d1 / "truth.json").read_bytes() == b"{}\n", msg)
        check("--force overwrites it",
              write_truth(d1, force=True) == "written"
              and json.loads((d1 / "truth.json").read_bytes()) == expected)

        # 10-11. a target that does not fit repo/
        bc._write_text(d1 / "spec.json", json.dumps(
            bc._spec("a_01", target="pkg/stock.py::nope"), indent=2) + "\n")
        ok, msg = raises(lambda: build_truth(d1), "found 0")
        check("a target that is not in repo/ is an error", ok, msg)
        bc._write_text(d1 / "spec.json", json.dumps(
            bc._spec("a_01", target="pkg/stock.py::Box"), indent=2) + "\n")
        ok, msg = raises(lambda: build_truth(d1), "function or method")
        check("a class target is an error", ok, msg)

    print("\nMAKE_TRUTH: ALL CHECKS PASSED" if not failures
          else f"\nMAKE_TRUTH: FAILED -> {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())