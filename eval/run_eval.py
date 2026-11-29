"""Minimal eval runner: run the real agent on the eval cases and score it honestly.

Per case: index a copy of repo/, run run_triage on log.txt, score retrieval (rank of the truth
chunk in the real retriever's top 10 for the agent's own query) and the fix (patch applies on a
fresh copy, case tests pass, was it marked verified). Failures get one category each.

    python eval/run_eval.py [case_id ...] [--llm groq|oracle] [--out FILE]

--llm oracle is a calibration model that knows the answer: it checks the harness, not the agent.
Running case tests executes the model-written function: acceptable only because every case was
written by the owner, in a temp copy, on a development machine. Never prints any API key.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval" / "tools"))

import casekit  # noqa: E402
from app.agent import llm_groq, prompts  # noqa: E402
from app.agent.llm_groq import make_groq_llm  # noqa: E402
from app.agent.runner import run_triage  # noqa: E402
from app.db.chunk_store import init_schema, init_vector_index, replace_repo_chunks  # noqa: E402
from app.db.connection import get_connection  # noqa: E402
from app.ingestion.ast_chunker import chunk_source, ingest_repo  # noqa: E402
from app.patch.service import make_patch_for_state  # noqa: E402
from app.search.dense_search import embed_missing_chunks  # noqa: E402
from app.search.embedder import Embedder  # noqa: E402
from app.search.hybrid import HybridRetriever  # noqa: E402
from app.search.reranker import Reranker  # noqa: E402

CASES_DIR = casekit.CASES_DIR
CACHE_DIR = ROOT / "eval" / ".cache" / "llm"
RESULTS_DIR = ROOT / "eval" / "results"
GIT_TIMEOUT = 30


def scrub(text: str) -> str:
    key = os.environ.get("GROQ_API_KEY")
    return text.replace(key, "***") if key else text


# ----------------------------------------------------------------------- LLMs
class CachedLLM:
    """The two LLM-protocol methods, answered from disk when seen before. Key = model + hash of
    prompts.py and llm_groq.py + the inputs. The real adapter is only built on a cache miss."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.model = os.environ.get("GROQ_MODEL", "")
        source = b"".join(Path(m.__file__).read_bytes() for m in (prompts, llm_groq))
        self.fingerprint = hashlib.sha256(source).hexdigest()
        self.hits = self.misses = 0
        self._inner = None

    def _cached(self, method: str, payload: dict, call):
        blob = json.dumps({"fp": self.fingerprint, "model": self.model, "method": method,
                           "payload": payload}, sort_keys=True, default=str)
        path = self.cache_dir / (hashlib.sha256(blob.encode("utf-8")).hexdigest() + ".json")
        if path.is_file():
            self.hits += 1
            return json.loads(path.read_text(encoding="utf-8"))
        self.misses += 1
        if self._inner is None:
            self._inner = make_groq_llm()
        result = call(self._inner)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(result, sort_keys=True).encode("utf-8"))
        return result

    def analyze(self, log):
        return self._cached("analyze", {"log": log}, lambda llm: llm.analyze(log))

    def draft_fix(self, log, hypothesis, chunks, feedback):
        payload = {"log": log, "hypothesis": hypothesis, "chunks": chunks, "feedback": feedback}
        return self._cached("draft_fix", payload,
                            lambda llm: llm.draft_fix(log, hypothesis, chunks, feedback))


class OracleLLM:
    """Knows the answer. A correct harness must score it as a success (negatives: a clean failure)."""

    def __init__(self, query, chunk_id, new_code):
        self.query, self.chunk_id, self.new_code = query, chunk_id, new_code

    def analyze(self, log):
        return {"hypothesis": "oracle", "search_query": self.query}

    def draft_fix(self, log, hypothesis, chunks, feedback):
        return {"hypothesis": hypothesis, "chunk_id": self.chunk_id, "new_code": self.new_code}


def oracle_for(case: Path) -> OracleLLM:
    truth = json.loads((case / "truth.json").read_text(encoding="utf-8"))
    if not truth["chunk_id"]:
        last_line = (case / "log.txt").read_text(encoding="utf-8").strip().splitlines()[-1]
        return OracleLLM(last_line, None, None)
    file_path, rest = truth["chunk_id"].split("::")
    qualified = rest.rsplit("@", 1)[0]
    fixed = (case / "fix" / file_path).read_text(encoding="utf-8")
    chunk = next(c for c in chunk_source(file_path, fixed) if c.qualified_name == qualified)
    return OracleLLM(qualified.split(".")[-1], truth["chunk_id"], chunk.content)


# ------------------------------------------------------------- one case
def index_case(conn, repo_name: str, path: Path, embedder) -> None:
    init_schema(conn)
    init_vector_index(conn)
    replace_repo_chunks(conn, repo_name, ingest_repo(path).chunks)
    embed_missing_chunks(conn, repo_name, embedder)


def drop_index(conn, repo_name: str) -> None:
    assert repo_name.startswith("eval_")  # never touch anyone else's rows
    with conn.cursor() as cur:
        cur.execute("DELETE FROM code_chunks WHERE repo_name = %s", (repo_name,))
    conn.commit()


def git_apply(patch_text: str, workdir: Path, patch_file: Path):
    patch_file.write_bytes(patch_text.encode("utf-8"))
    for extra in (["--check"], []):
        p = subprocess.run(["git", "-c", "core.autocrlf=false", "apply", *extra, str(patch_file)],
                           cwd=workdir, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=GIT_TIMEOUT)
        if p.returncode != 0:
            return False, scrub(p.stderr.strip())[:300]
    return True, ""


def score_retrieval(r: dict, retriever) -> None:
    ranked = [h.chunk["chunk_id"] for h in retriever.search(r["search_query"], top_k=10)]
    rank = ranked.index(r["truth_chunk_id"]) + 1 if r["truth_chunk_id"] in ranked else None
    r.update(ranked_top10=ranked, rank=rank, hit1=rank == 1,
             hit3=rank is not None and rank <= 3, rr=1 / rank if rank else 0.0,
             agent_saw_matches=r["agent_saw"] == ranked[:3])


def score_fix(r: dict, state: dict, case_dir: Path, repo_name: str, work: Path) -> None:
    info = make_patch_for_state(state, repo_name, f"eval-{r['case_id']}",
                                repos_dir=work, patch_dir=work / "patches")
    r["patch_error"] = info["patch_error"]
    if not info["patch"]:
        return
    fresh = work / "fresh"
    shutil.copytree(case_dir / "repo", fresh, ignore=shutil.ignore_patterns("__pycache__"))
    r["patch_applies"], r["git_message"] = git_apply(info["patch"], fresh, work / "fix.patch")
    tests = case_dir / "tests"
    if r["patch_applies"] and tests.is_dir():
        summary = casekit.parse_unittest(casekit.run_tests(fresh, tests))
        r["tests"], r["tests_pass"] = summary, summary["ok"]


def error_category(name: str) -> str:
    if "Timeout" in name:
        return "timeout"
    if name == "LLMOutputError":
        return "malformed LLM output"
    return "other"


def classify(r: dict):
    """Failure category of a positive case. First matching rule wins; None means success."""
    if r["error"]:
        return error_category(r["error"]["type"])
    if r["status"] != "passed":
        if not r["hit3"]:
            return "retrieval miss"
        if "must contain 'chunk_id' and 'new_code'" in (r["verification_feedback"] or ""):
            return "malformed LLM output"
        if r["proposed_chunk_id"] != r["truth_chunk_id"]:
            return "wrong function chosen"
        return "other"  # right function, but the verifier rejected every draft
    if r["patch_error"]:
        return "stale-index refusal" if "re-ingest" in r["patch_error"] else "other"
    if not r["patch_applies"]:
        return "other"
    if r["tests_pass"]:
        return None
    if not r["hit3"]:
        return "retrieval miss"
    if r["proposed_chunk_id"] != r["truth_chunk_id"]:
        return "wrong function chosen"
    return "compiles but tests fail"


def negative_category(r: dict):
    if r["error"]:
        return error_category(r["error"]["type"])
    return "confident patch on unrelated log" if r["status"] == "passed" else None


def run_case(case_dir: Path, llm, embedder, reranker, work: Path) -> dict:
    truth = json.loads((case_dir / "truth.json").read_text(encoding="utf-8"))
    log = (case_dir / "log.txt").read_text(encoding="utf-8")
    repo_name = f"eval_{truth['case_id']}"
    checkout = work / repo_name
    shutil.copytree(case_dir / "repo", checkout, ignore=shutil.ignore_patterns("__pycache__"))
    r = {"case_id": truth["case_id"], "bug_type": truth["bug_type"],
         "difficulty": truth["difficulty"], "expect": truth["expect"],
         "truth_chunk_id": truth["chunk_id"], "error": None, "rank": None, "hit1": False,
         "hit3": False, "rr": 0.0, "ranked_top10": [], "patch_applies": None,
         "tests_pass": None, "patch_error": None, "git_message": None}
    cache0 = (getattr(llm, "hits", 0), getattr(llm, "misses", 0))
    t0 = time.monotonic()
    conn = get_connection()
    try:
        index_case(conn, repo_name, checkout, embedder)
        try:
            state = run_triage(log, repo_name, llm, embedder, reranker)
        except Exception as exc:  # recorded for this case, never fatal for the run
            state = {}
            r["error"] = {"type": type(exc).__name__, "message": scrub(str(exc))[:300]}
        fix = state.get("proposed_fix") or {}
        r.update(status=state.get("evaluation_status"), attempts=state.get("attempts"),
                 search_query=state.get("search_query"), hypothesis=state.get("hypothesis"),
                 verification_feedback=state.get("verification_feedback"),
                 proposed_chunk_id=fix.get("chunk_id"), diff=state.get("diff_preview"),
                 agent_saw=[c["chunk_id"] for c in state.get("retrieved_chunks", [])])
        if r["truth_chunk_id"] and r["search_query"]:
            score_retrieval(r, HybridRetriever(conn, repo_name, embedder, reranker))
    finally:
        drop_index(conn, repo_name)
        conn.close()
    if r["status"] == "passed":
        score_fix(r, state, case_dir, repo_name, work)
    r["seconds"] = round(time.monotonic() - t0, 1)
    r["llm_cache"] = {"hits": getattr(llm, "hits", 0) - cache0[0],
                      "misses": getattr(llm, "misses", 0) - cache0[1]}
    if truth["expect"] == "fix":
        r["success"] = bool(r["status"] == "passed" and r["patch_applies"] and r["tests_pass"])
        r["category"] = None if r["success"] else classify(r)
    else:
        r["category"] = negative_category(r)
        r["success"] = r["category"] is None
    return r


# ------------------------------------------------------------------- report
def yn(value) -> str:
    return "-" if value is None else ("yes" if value else "no")


def report(results: list) -> list:
    print(f"\n{'case':8}{'diff':5}{'rank':>5}  {'status':9}{'tries':>5}  {'applies':8}{'tests':7}"
          f"{'llm h/m':>8}{'sec':>7}  outcome")
    for r in results:
        print(f"{r['case_id']:8}{(r['difficulty'] or '-'):5}{str(r['rank'] or '-'):>5}  "
              f"{str(r.get('status') or 'error'):9}{str(r.get('attempts') or '-'):>5}  "
              f"{yn(r['patch_applies']):8}{yn(r['tests_pass']):7}"
              f"{r['llm_cache']['hits']:>4}/{r['llm_cache']['misses']:<3}{r['seconds']:>7}  "
              f"{'success' if r['success'] else r['category']}")
    pos = [r for r in results if r["expect"] == "fix"]
    neg = [r for r in results if r["expect"] != "fix"]
    lines = []
    if pos:
        n = len(pos)
        verified = [r for r in pos if r.get("status") == "passed"]
        lines.append(f"Retrieval ({n} positive cases): Hit@1 {sum(r['hit1'] for r in pos)}/{n}, "
                     f"Hit@3 {sum(r['hit3'] for r in pos)}/{n}, "
                     f"MRR@10 {sum(r['rr'] for r in pos) / n:.3f}")
        lines.append(f"Fix ({n} positive cases): verified {len(verified)}/{n}, patch applies "
                     f"{sum(1 for r in verified if r['patch_applies'])}/{len(verified)} of verified, "
                     f"tests pass {sum(1 for r in verified if r['tests_pass'])}/{len(verified)} "
                     f"of verified, working fix {sum(r['success'] for r in pos)}/{n}")
        lines.append("Verified but not a working fix: "
                     f"{sum(1 for r in verified if not r['success'])}")
    if neg:
        lines.append(f"Negative ({len(neg)} cases): clean failure {sum(r['success'] for r in neg)}/{len(neg)}")
    counts = Counter(r["category"] for r in results if not r["success"])
    lines.append("Failure categories: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none"))
    print()
    for line in lines:
        print(line)
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run the agent on the eval cases and score it.")
    ap.add_argument("case_ids", nargs="*", help="default: every case that has a truth.json")
    ap.add_argument("--llm", choices=("groq", "oracle"), default="groq")
    ap.add_argument("--out", help="results file (default: eval/results/run_<UTC time>_<llm>.json)")
    args = ap.parse_args(argv)
    ids = args.case_ids or sorted(p.name for p in CASES_DIR.iterdir() if (p / "truth.json").is_file())

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ignore = CACHE_DIR.parent / ".gitignore"  # keeps the cache out of git without touching .gitignore
    if not ignore.exists():
        ignore.write_bytes(b"*\n")
    if args.llm == "groq":
        print(f"model: {os.environ.get('GROQ_MODEL') or '(not set)'}   "
              f"GROQ_API_KEY: {'set' if os.environ.get('GROQ_API_KEY') else 'missing'}")

    print("Loading embedder and reranker ...", flush=True)
    embedder, reranker = Embedder(), Reranker()
    cached = CachedLLM(CACHE_DIR)
    results = []
    for cid in ids:
        case = CASES_DIR / cid
        llm = oracle_for(case) if args.llm == "oracle" else cached
        print(f"running {cid} ...", flush=True)
        with tempfile.TemporaryDirectory(prefix="eval_run_", ignore_cleanup_errors=True) as td:
            results.append(run_case(case, llm, embedder, reranker, Path(td)))
    lines = report(results)

    when = datetime.now(timezone.utc)
    out = Path(args.out) if args.out else RESULTS_DIR / f"run_{when:%Y%m%d_%H%M%S}_{args.llm}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    doc = {"when_utc": when.isoformat(timespec="seconds"), "llm": args.llm,
           "model": os.environ.get("GROQ_MODEL") if args.llm == "groq" else "oracle",
           "python": sys.version.split()[0], "summary": lines, "cases": results}
    out.write_bytes((json.dumps(doc, indent=2, default=str) + "\n").encode("utf-8"))
    print(f"\nresults written to {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}")
    print(f"EVAL_RUN: done ({len(results)} case(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())