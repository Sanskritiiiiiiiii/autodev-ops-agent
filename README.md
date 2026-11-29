# AutoDev-Ops Agent

An autonomous incident triage and root-cause analysis engine. Submit a production log or stack
trace; the agent finds the relevant code in your repository, drafts a fix, verifies it, and emits a
`git apply`-able patch (and, optionally, a draft GitHub pull request) while streaming its reasoning
live to your terminal.

```
$ python -m app.cli.triage_cli submit --repo sample_repo --log-file scripts/sample_error.log
```

## Measured results (pilot evaluation)

The agent is evaluated on a small hand-built benchmark: 6 cases (5 injected bugs plus 1 unrelated
log) on one purpose-built repository, one run, nothing tuned. Details, method and limits are in
[Evaluation](#evaluation).

| What was measured | Result |
|---|---|
| Faulty function in the agent's top 3 retrieved chunks | **5 / 5** bug cases (top 1: 2 / 5) |
| Fix that applies with `git apply` and passes the case's tests | **4 / 5** bug cases |
| "Verified" by the agent but failing the tests | **1 / 5** |
| Unrelated log correctly refused (no patch) | **0 / 1** |

Two failures are documented rather than hidden: a misleading traceback where the agent patched the
symptom instead of the cause, and an unrelated log where it still produced a confident patch. Six
cases is a pilot, so read these as counts, not as accuracy percentages.

## How it works

```mermaid
flowchart LR
    CLI["Rich CLI or curl"] -->|"POST submit"| API["FastAPI API"]
    CLI <-->|"SSE stream"| API
    API -->|"job hash and XADD"| R[("Redis<br/>job hash, job stream,<br/>per-job event streams")]
    API -->|"XREAD events"| R
    R -->|"XREADGROUP"| W["Worker (asyncio)"]
    W -->|"agent thread"| A["LangGraph agent"]
    A --> S["Hybrid search<br/>BM25, pgvector, RRF, reranker"]
    S --> P[("PostgreSQL + pgvector<br/>code chunks and embeddings")]
    A -->|"tool calling"| L["Groq LLM"]
    W --> PB["Patch builder"] --> F["patches folder (.patch files)"]
    W -.->|"optional"| G["GitHub draft PR"]
    W -->|"step events and result"| R
    I["index_repo CLI"] --> P
```

### Life of a job

```mermaid
sequenceDiagram
    participant C as CLI
    participant A as API
    participant R as Redis
    participant W as Worker
    participant G as Agent thread
    C->>A: POST submit (repo_name, log)
    A->>R: HSET job and XADD stream (one transaction)
    A-->>C: 202 with job_id
    C->>A: GET stream for job_id
    W->>R: XREADGROUP
    W->>R: status processing, event job_started
    W->>G: run the agent via asyncio.to_thread
    loop each graph step
        G->>R: XADD step event
        R-->>A: XREAD
        A-->>C: SSE event
    end
    W->>R: store result, status completed, event job_completed
    W->>R: XACK and XDEL
    A-->>C: job_completed, stream closes
```

### The agent graph

The control flow is explicit, not free-form: the model never chooses which tool to call next.

```mermaid
flowchart TD
    S([start]) --> analyze_log
    analyze_log --> retrieve_code
    retrieve_code --> draft_fix
    draft_fix --> verify
    verify -->|passed| output_diff
    verify -->|"failed, attempts below 3"| draft_fix
    verify -->|"failed, attempts at 3"| E([end])
    output_diff --> E
```

| Node | What it does |
|---|---|
| `analyze_log` | The LLM reads the log and returns a root-cause hypothesis and a short code-search query (identifiers first). |
| `retrieve_code` | Hybrid search over the indexed repository returns the top 3 chunks. |
| `draft_fix` | The LLM names one retrieved function or method and returns its full replacement. On a retry it also sees why the previous draft was rejected. |
| `verify` | Deterministic checks (below) on the replacement code. |
| `output_diff` | Builds a diff preview for the live display. |

After the graph, the worker builds the real patch from the file on disk and, if configured, opens a draft PR.

## Design decisions

### AST chunking instead of fixed-size text windows

Repositories are parsed with Python's `ast` module and split exactly at function, method and class boundaries.

| Advantage | Why it matters here |
|---|---|
| Chunks are semantic units | Retrieval returns whole functions, so the model sees complete context, never half a function. |
| Exact metadata | Each chunk carries file path, qualified name (`ConnectionPool.acquire`), type, and a 1-based line range. This is what makes precise patches possible. |
| Safe edits | Because a chunk is a whole function, the model can return a replacement for exactly that line range, and we compute the diff ourselves (models are unreliable at writing diff line numbers). |
| Drift detection | Before patching, the file's lines are compared to the indexed chunk. A stale index is refused instead of producing a patch that will not apply. |
| No duplication | A class chunk contains the class text *minus* method bodies (header, docstring, attributes). Methods are their own chunks. Decorators are included in a function's span. |
| Deterministic | No heuristics or token counts; the same repo always yields the same chunks in the same order. |
| Fault tolerant | A file with a syntax or encoding error is skipped and reported; it never aborts indexing. |

Scope limits: Python only; module-level statements (constants, top-level scripts) and functions defined
under `if`/`try` blocks at module level are not chunked; nested functions stay inside their parent chunk.

### Hybrid retrieval

1. **BM25** (`rank-bm25`) with an identifier-aware tokenizer: `ERR_DB_TIMEOUT` is indexed whole *and* as `err`, `db`, `timeout`; `DatabaseTimeout` as `databasetimeout`, `database`, `timeout`. No stemming, because exact identifiers matter in code.
2. **Dense** search in PostgreSQL with pgvector, using `BAAI/bge-base-en-v1.5` (768 dimensions, cosine, HNSW index). Queries get the model's recommended retrieval prefix; documents do not.
3. **Reciprocal Rank Fusion** (k = 60) merges the two rankings without needing comparable scores.
4. A **cross-encoder** (`cross-encoder/ms-marco-MiniLM-L-6-v2`) reranks the fused top 10 and the top 3 go to the model.

Dense search is weak on exact identifiers and BM25 is weak on paraphrase; fusing them covers both. The reranker was trained on web text, not code, so treat its ordering as a strong hint rather than a guarantee.

### Reliable agent output

- **Structured output via forced tool calling** (`submit_analysis`, `submit_fix`) at temperature 0; arguments are parsed as JSON, never scraped from prose.
- The `chunk_id` field of `submit_fix` is a JSON-schema **enum of the retrieved function and method chunk ids**, so the model cannot name code it was not shown.
- **Bounded retries:** up to 3 draft/verify rounds, with the verifier's message fed back to the model.
- **Verification** is deterministic: `ast.parse` and `compile()` (catches syntax errors and compile-time errors such as `await` outside `async`), exactly one top-level function whose name is unchanged, and rejection of no-op fixes. **The agent does not run tests**, and no linter is used. A "verified" fix is a syntactically valid, structurally sane replacement, not a proven-correct one. The [evaluation](#evaluation) measures how far that signal overstates success.

### Queue: Redis Streams, no Celery

A custom asyncio worker on Redis Streams consumer groups keeps dependencies minimal, fits the async
stack (and Windows), and reuses Redis for live events.

- **At-least-once delivery.** A job is acknowledged only after its result is stored. A crashed worker's job is reclaimed (`XAUTOCLAIM`) after 5 minutes idle. **Handlers must be idempotent.**
- **Retries:** up to 3 deliveries, then the job is marked `failed`. `PermanentJobError` (for example an unindexed repo) fails immediately with no retries.
- **Per-job timeout** (240 s, always shorter than the claim window). The agent runs in `asyncio.to_thread`, so the event loop stays responsive; a timed-out thread cannot be killed and finishes in the background.
- **Housekeeping:** acknowledged entries are deleted from the stream (it only holds unprocessed jobs); finished job hashes expire after 7 days; per-job event streams expire 24 hours after their last event.
- Scale by running more worker containers; each loads its own models.

### Live streaming (SSE)

`GET /api/v1/triage/stream/{job_id}` reads the job's Redis event stream and forwards it with
`sse-starlette`.

- **Replay:** connecting late replays the job's full history.
- **Resume:** the SSE `id` is the Redis stream ID; the standard `Last-Event-ID` header continues after that event. The CLI reconnects automatically (up to 3 times).
- The stream closes after a terminal event; an idle job ends with a `timeout` event after 15 minutes.
- Errors: `404` unknown or malformed job id, `400` bad `Last-Event-ID`.

### Patches

The real patch is computed against the actual file on disk, not the indexed copy. It handles LF and
CRLF files, a last line with no trailing newline (git's `\ No newline at end of file` marker), and is
written as bytes so Windows cannot rewrite line endings. It refuses UTF-8 BOM files, non-UTF-8 files,
paths escaping the repo, missing files, stale indexes and no-op fixes. A patch problem never fails
the job: the verified fix is still stored, with `patch_error` set.

### Optional draft GitHub PR

Off unless `GITHUB_TOKEN` is set **and** the repo is mapped in `AUTODEV_GITHUB_REPOS`. It uses the
GitHub REST API over stdlib `urllib` (no extra dependency): branch `autodev/<job_id>`, one commit
through the Contents API, then a **draft** PR whose body contains the hypothesis, the patch and an
explicit note that tests were not run.

- It first compares the remote base-branch file with the local original (ignoring line-ending differences) and refuses, with no side effects, if they differ.
- It follows the remote file's line-ending style.
- It is idempotent for a given job: an existing PR is returned, and an existing branch is resumed.
- A GitHub failure never fails the job; `pr_error` is stored instead.

## Setup (Docker)

Requirements: Docker with Compose v2, a Groq API key and a Groq model that supports tool calling
(see the Groq docs). Python 3.11 is only needed on the host to run the CLI.

```bash
# 1. configure
cp .env.example .env            # edit: POSTGRES_PASSWORD, AUTODEV_API_KEY, GROQ_API_KEY, GROQ_MODEL
                                # generate an API key (16+ chars):
                                #   python -c "import secrets; print(secrets.token_urlsafe(32))"
mkdir -p repos patches
cp -r sample_repo repos/sample_repo      # repos you want triaged live under ./repos/<name>

# 2. build and start (first build downloads CPU-only PyTorch)
docker compose up -d --build
docker compose ps               # postgres, redis, api: healthy; worker: running

# 3. index a repository (the first run downloads the embedding model into a volume)
docker compose run --rm worker python -m app.cli.index_repo --path /repos/sample_repo --name sample_repo

# 4. install the CLI's dependencies on the host and run it
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export AUTODEV_API_KEY=<same value as in .env>      # the CLI reads the key from the environment only
python -m app.cli.triage_cli submit --repo sample_repo --log-file scripts/sample_error.log
```

Windows PowerShell equivalents: `Copy-Item .env.example .env`, `mkdir repos, patches`,
`Copy-Item -Recurse sample_repo repos\sample_repo`, `.venv\Scripts\Activate.ps1`,
`$env:AUTODEV_API_KEY = "<value from .env>"`.

A verified fix prints the patch path (`/data/patches/<job_id>.patch` inside the container, which is
`./patches/<job_id>.patch` on your host). Apply it:

```bash
git apply --check path/to/patch.patch    # silent means it applies
git apply path/to/patch.patch
```

Run it from the root of the repository the patch was made for. Patch paths are relative to that
repository's root; for the bundled sample from this project's root, use
`git apply --directory=sample_repo patches/<job_id>.patch`.

### Indexing your own repository

Put (or copy) the checkout at `./repos/<name>` and run the `index_repo` command with
`--path /repos/<name> --name <name>`. Submit jobs with `--repo <name>`. Re-run it after the code
changes, because patches are refused if the file no longer matches the index.

### Optional: draft GitHub PRs

Set in `.env`:

```
GITHUB_TOKEN=<fine-grained token limited to the target repo: Contents + Pull requests, read and write>
AUTODEV_GITHUB_REPOS=sample_repo=youruser/yourrepo
AUTODEV_GITHUB_BASE_BRANCH=main
```

The GitHub repository must contain the files at the same relative paths as your local checkout (for
the sample: `shop/db.py` at the repo root). Then `docker compose up -d worker` to apply the change.

## Local development (without containerising the app)

Run only the infrastructure in Docker and the Python processes on the host:

```bash
docker compose up -d postgres redis
export POSTGRES_PASSWORD=<value from .env>      # host scripts default to localhost:5433
export AUTODEV_API_KEY=<value from .env>
export GROQ_API_KEY=... GROQ_MODEL=...
uvicorn app.api.main:app --port 8000            # terminal 1
python -m app.queue.run_worker                  # terminal 2
python -m app.cli.index_repo --path sample_repo --name sample_repo
python -m app.cli.triage_cli submit --repo sample_repo --log-file scripts/sample_error.log
```

## Using the API directly

The submit and stream endpoints require an `X-API-Key` header that matches `AUTODEV_API_KEY`
(compared in constant time). `/docs` and `/openapi.json` stay public.

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/triage/submit \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $AUTODEV_API_KEY" \
  --data-binary "@scripts/sample_payload.json"
# {"job_id":"<32 hex chars>","status":"queued"}

curl -N -H "X-API-Key: $AUTODEV_API_KEY" http://127.0.0.1:8000/api/v1/triage/stream/<job_id>
```

On Windows PowerShell use `curl.exe`.

| Event (SSE `event:`) | Meaning | Data |
|---|---|---|
| `job_started` | an attempt began | `attempt` |
| `step` | a graph node finished | per node: hypothesis and query / retrieved chunks / draft code / verdict / diff |
| `job_retrying` | the attempt failed, will retry | `attempt`, `error` |
| `job_completed` | terminal | `result` (see below) |
| `job_failed` | terminal | `error` |
| `timeout`, `stream_error` | terminal, stream problem | details |

`result` fields: `evaluation_status` (`passed` or `failed`), `attempts`, `hypothesis`, `search_query`,
`verification_feedback`, `proposed_fix` (only when passed), `diff_preview`, `retrieved`, `patch`,
`patch_path`, `patch_error`, `pr_url`, `pr_number`, `pr_error`.

A job's `status` is `completed` whenever the agent finished; the verdict is
`result.evaluation_status`. A job is `failed` only when it errored permanently.

### CLI

```
python -m app.cli.triage_cli [--api URL] submit --repo NAME --log-file FILE
python -m app.cli.triage_cli [--api URL] watch JOB_ID      # live or replay
```

Exit codes: `0` verified fix, `1` completed without a verified fix, `2` usage error, `3` job failed,
`4` stream or connection problem.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `POSTGRES_PASSWORD` | none, required | Postgres password (Compose refuses to start without it) |
| `POSTGRES_USER` / `POSTGRES_DB` | `autodev` | Postgres user and database |
| `POSTGRES_HOST` / `POSTGRES_PORT` | `localhost` / `5433` | Where host-side code finds Postgres (set to `postgres` / `5432` in the worker container) |
| `POSTGRES_HOST_PORT` | `5433` | Host port the Postgres container is published on (127.0.0.1 only) |
| `REDIS_HOST` / `REDIS_PORT` | `localhost` / `6379` | Redis location |
| `AUTODEV_API_KEY` | none, required by Compose (16+ characters) | API authentication (`X-API-Key`); the CLI reads it from the environment |
| `GROQ_API_KEY`, `GROQ_MODEL` | none, required by the worker | LLM access; the model must support tool calling |
| `GITHUB_TOKEN`, `AUTODEV_GITHUB_REPOS`, `AUTODEV_GITHUB_BASE_BRANCH` | empty, empty, `main` | Optional draft PRs |
| `AUTODEV_REPOS_DIR` | project root (`/repos` in the container) | Repo checkouts live at `<dir>/<repo_name>` |
| `AUTODEV_PATCH_DIR` | `./patches` (`/data/patches` in the container) | Where `.patch` files are written |
| `AUTODEV_JOB_TTL_S` | `604800` (7 days) | Expiry of finished job hashes |
| `REPOS_HOST_DIR`, `PATCHES_HOST_DIR` | `./repos`, `./patches` | Compose bind-mount sources |

## Project structure

```
app/
  ingestion/   AST chunker and chunk models
  db/          connection, schema, chunk store
  search/      tokenizer, BM25, embedder, dense search, reranker, hybrid retriever (RRF)
  agent/       state, tools, graph, prompts, Groq adapter, runner
  queue/       jobs, events, worker, errors, triage handler, worker entry point
  patch/       patch builder and service
  github/      REST client, draft-PR logic, service
  api/         FastAPI app, schemas, SSE endpoint, API-key auth
  cli/         SSE client, renderer, triage CLI, index_repo
eval/
  base_repos/  the purpose-built repository the cases are made from
  cases/       one folder per evaluation case (spec, scenario, tests, reference fix, log, truth)
  tools/       case builder, truth and log generators, shared helpers
  validate_cases.py   independent checker for every case
  run_eval.py         the evaluation runner
  results/     recorded runs (JSON)
scripts/       verification scripts and sample data
Dockerfile, docker-compose.yml, .env.example
```

## Testing

Every module ships with a deterministic verification script (19 in total). Scripts that load the
embedding models need Postgres and Redis running; none of them needs a real API key except
`verify_llm_live.py` and the job step of `verify_stack.py`. Host-side scripts need `POSTGRES_PASSWORD`
set to match `.env`.

| Script | Covers |
|---|---|
| `verify_infra.py` | dependency imports, Postgres and pgvector, Redis |
| `verify_ingestion.py` | AST chunking, metadata, line ranges, syntax-error handling |
| `verify_bm25.py`, `verify_dense.py`, `verify_hybrid.py` | schema, BM25, embeddings and pgvector search, RRF and reranking |
| `verify_submit.py` | submit endpoint and Redis enqueue (needs the API running) |
| `verify_auth.py` | API-key authentication, with and without a key configured |
| `verify_worker.py` | consumer group, ack, retry, timeout, crash recovery |
| `verify_agent.py` | agent tools and graph transitions, including the retry loop |
| `verify_llm_adapter.py` | the LLM adapter, against a fake client |
| `verify_llm_live.py` | a real Groq model through the full graph (needs the Groq variables) |
| `verify_triage_worker.py` | the graph wired into the worker, off the event loop |
| `verify_events.py` | per-job event streams |
| `verify_sse.py` | SSE endpoint, replay, resume, the CLI client, the renderer |
| `verify_patch.py` | patches validated with real `git apply` (LF, CRLF, no trailing newline) |
| `verify_github_pr.py` | draft-PR flow against a fake GitHub API |
| `verify_cleanup.py`, `verify_index_cli.py` | stream cleanup, expiry, `index_repo` |
| `verify_stack.py` | the live Compose stack, including one real job |

The verification scripts check that the code works. The [evaluation](#evaluation) below checks how
well the agent does its job.

## Evaluation

The verification scripts prove that each module behaves as designed, but they cannot say whether the
agent finds and fixes real bugs. And the agent's own "verified" label only means the replacement
parses and compiles. So the project includes a small evaluation harness that measures two things
independently:

1. **Retrieval:** is the faulty function among the chunks the agent is shown?
2. **Fix quality:** does the proposed patch apply and make the case's tests pass?

### Dataset

`eval/base_repos/inventory` is a small inventory application: 6 modules and 43 chunks (40 functions
and methods). It is deliberately not trivial for retrieval: it contains 7 pairs of look-alike
function names (for example `find_item` / `find_items`, `pick_slot` / `pick_slots`; identical
`__init__` names are not counted) and 3 near-duplicate function bodies (for example `net_price` /
`gross_price`).

`eval/cases` holds 6 cases built from it:

| Case | Bug | Where | Log shows |
|---|---|---|---|
| `inv_01` | off-by-one | `Warehouse.pick_slots` | traceback naming the function (L1) |
| `inv_02` | missing None check | `Warehouse.reserve` | only a file and line from a logging wrapper (L2) |
| `inv_03` | wrong operator | `reorder_needed` | traceback that ends in a different function, `build_purchase_order` (L3) |
| `inv_04` | wrong dictionary key | `StockItem.to_record` | traceback naming the function (L1) |
| `inv_05` | mutable default argument | `Warehouse.add_batch` | only a file and line from a consistency check (L2) |
| `inv_06` | none (negative case) | | a log from an unrelated program; the correct behavior is to produce no patch |

Each case contains a recipe (an exact-string bug injection), a scenario script, tests, a generated
buggy copy of the repository, the reference fix (the exact reverse of the injection), the correct
answer, and a log produced by really running the failing code.

An independent validator (`eval/validate_cases.py`) checks every case without trusting the builders:
the tests fail on the buggy repo and pass with the reference fix; the fix changes only the target
function; the log is regenerated by re-running the scenario and compared; the scenario runs silently
once fixed; the difficulty label matches the real log; negative cases really are negative; and each
base repository has at least 30 chunks plus the look-alike names and bodies described above.

### Method

`eval/run_eval.py` runs the real pipeline in process, once per case:

- It indexes a copy of the buggy repository, runs the real agent on `log.txt`, and records everything.
- **Retrieval** is the rank of the correct function in the top 10 results of the same retriever for the agent's own search query (the agent itself only sees the top 3). It reports Hit@1, Hit@3 and MRR@10.
- **Fix quality** builds the real patch, applies it to a fresh copy of the buggy repository with `git apply`, and runs the case's tests. A "working fix" needs all three: verified, applies, tests pass.
- **Negative case:** a clean failure means no patch. A patch produced for an unrelated log counts as a failure.
- Every failure gets one category, and the raw evidence stays in the results file.
- LLM answers are cached on disk (the key includes the model and a hash of the prompt code), so reruns are free and reproducible.
- **Calibration:** before measuring the real model, the runner is run with `--llm oracle`, a fake model that knows the correct answers. A correct harness must score it perfectly, and it did (5 of 5 bug cases fixed, the negative case a clean failure).

### Results

One run, nothing tuned, model `openai/gpt-oss-120b` through Groq (run of 2026-11-28; raw data in
`eval/results/run_20261128_143627_groq.json`).

| Case | Difficulty | Rank of correct function | Verified | Patch applies | Tests pass | Outcome |
|---|---|---|---|---|---|---|
| `inv_01` | L1 | 1 | yes | yes | yes | success |
| `inv_02` | L2 | 2 | yes | yes | yes | success |
| `inv_03` | L3 | 3 | yes | yes | **no** | wrong function chosen |
| `inv_04` | L1 | 1 | yes | yes | yes | success |
| `inv_05` | L2 | 2 | yes | yes | yes | success |
| `inv_06` | negative | n/a | yes | yes | n/a | confident patch on an unrelated log |

- **Retrieval:** correct function in the top 1 for 2 of 5 bug cases, in the top 3 for 5 of 5 (MRR@10 0.667).
- **Fix:** verified 5 of 5, patch applies 5 of 5, tests pass 4 of 5. Working fix 4 of 5.
- **Verified but not a working fix:** 1.
- **Negative:** clean failure 0 of 1.

### What the failures show

- **Retrieval is not the weak point; choosing between neighbours is.** The correct function was always among the three chunks shown to the model, but it was ranked first only twice.
- **Misleading traceback (`inv_03`).** The crash surfaced in `build_purchase_order` (`min()` of an empty list), and the agent added a guard there. The real bug was one step earlier: `reorder_needed` used the wrong comparison and returned an empty list. The patch removes the crash and leaves the bug, so the tests still fail.
- **"Verified" overstates success.** That same patch was marked `passed` because it compiles. Running the tests exposed the gap: 1 of 5 verified fixes did not work.
- **No way to say "this log is not about this repo" (`inv_06`).** For a log from an unrelated program, the agent still picked `Warehouse.count_units` and wrote a plausible-sounding hypothesis. There is no abstain path.

### Limits of this evaluation

- 6 cases on one repository, one run. A single case changes a count by one, so results are reported as counts, not percentages, and no comparison between settings is attempted.
- The repository and the bugs were written for this evaluation (injected single-token bugs), not collected from real projects.
- All cases belong to one repository, so there is no held-out set. If the agent is tuned against these cases, the improvement should not be reported as a result without new cases.
- The runner executes model-written code in a temporary copy to run the tests. That is acceptable only because every case was written by the project owner.

### Reproduce

Needs Postgres, the models and a Groq key, as in [Local development](#local-development-without-containerising-the-app).

```bash
docker compose up -d postgres
export POSTGRES_PASSWORD=...   # values from .env; do not print or commit them
export GROQ_API_KEY=... GROQ_MODEL=...

python eval/validate_cases.py            # prove every case is valid (no Postgres or key needed)
python eval/run_eval.py --llm oracle     # free calibration run with a fake model that knows the answers
python eval/run_eval.py --llm groq       # the real measurement (cached answers are reused)
```

The first real run needs at most about 4 model calls per case; reruns read the cache.

## Security posture and known limitations

Be honest with yourself about these before exposing the service:

- **API-key authentication only.** The submit and stream endpoints require an `X-API-Key` header, checked in constant time against `AUTODEV_API_KEY` (at least 16 characters, or the API refuses to start; Compose requires it). If the variable is unset the API runs open with a startup warning, which is for development only. There is **no rate limiting, no TLS and no per-user identity** (one shared key). Ports are bound to `127.0.0.1`. Do not publish them to a network without a reverse proxy (Caddy, nginx or a cloud load balancer) that adds TLS and rate limits.
- **Your logs and code leave the machine.** Logs and retrieved code chunks are sent to the configured LLM provider, and the PR body contains the model's summary. Do not submit logs that contain secrets or data you may not share.
- **"Verified" is a syntax check.** The agent does not execute or test its fixes. In the evaluation, 1 of 5 verified fixes failed its tests. Review every patch and PR before merging; PRs are drafts for that reason.
- **It does not abstain.** Given a log unrelated to the indexed repository, it still produced a confident patch (0 of 1 correctly refused in the evaluation).
- **Misleading tracebacks are hard.** The agent tends to fix the function named in the traceback, even when the real cause is upstream.
- **Scope of a fix:** one function or method per job, Python only.
- **Index freshness:** re-run `index_repo` after the code changes; otherwise patches are refused.
- **Single replica semantics:** delivery is at-least-once; a timed-out agent thread cannot be killed.
- **Performance:** the BM25 index is rebuilt for every job.
- **Image size:** one image serves the API and the worker, so the API carries PyTorch it does not use.
- **Secrets** are read from environment variables (`.env` is gitignored and excluded from the image). Use your platform's secret manager in production.

## Ideas for the future

- Run the target repository's tests in a sandbox as part of verification, so "verified" means more than "compiles", and before opening a PR.
- Let the agent abstain when the log does not match anything in the indexed repository.
- Follow the data upstream: when a crash is caused by bad input, look at the function that produced that input.
- A larger evaluation: more cases, more repositories, a held-out split and repeated runs, so that settings can be compared meaningfully.
- Cache the BM25 retriever per repository, module-level and multi-language chunking (for example with `tree-sitter`), separate lean API and worker images, per-user API keys, and multi-file fixes.
