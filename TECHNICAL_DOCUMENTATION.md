# play-agent — Technical Documentation

> **How this document was produced.** Every statement below was derived from the
> source in `src/play_agent/`, `tests/`, `scripts/` and `.github/`, not from the
> README. Behaviour was additionally checked by running the unit suite
> (275 tests passed), the adversarial suite (6/6 blocked), direct calls into the
> patch validator, and a real end-to-end run on GitHub Actions (see §13). Where
> something could not be established from the code it is marked **Unknown**.
> Findings that were reproduced by execution are labelled *confirmed*; findings
> from code reading alone are labelled *potential*.
>
> Code comments refer to design sections as "Sec N" / "ADR-N". These point at
> `docs/architecture.md`, which is a design document and is **not** treated as
> evidence here.

## Contents

1. [Project overview](#1-project-overview)
2. [Technology stack](#2-technology-stack)
3. [Project structure](#3-project-structure)
4. [System architecture](#4-system-architecture)
5. [Core execution flows](#5-core-execution-flows)
6. [APIs and interfaces](#6-apis-and-interfaces)
7. [Data architecture](#7-data-architecture)
8. [Core business logic](#8-core-business-logic)
9. [Background processing and concurrency](#9-background-processing-and-concurrency)
10. [Error handling and reliability](#10-error-handling-and-reliability)
11. [Security](#11-security)
12. [Configuration and deployment](#12-configuration-and-deployment)
13. [Testing](#13-testing)
14. [Limitations and technical debt](#14-limitations-and-technical-debt)

---

## 1. Project overview

**What it does.** `play-agent` is a command-line tool that repairs *stale
locators* in failing Playwright (TypeScript) end-to-end tests. Given a spec file
and the exact title of a failing test, it:

1. reads Playwright's JSON report to collect failure evidence;
2. asks an LLM (Groq) which locator calls in the test are most likely stale and
   what to replace them with;
3. validates each proposed replacement structurally with a tree-sitter AST
   check and a method/argument allowlist;
4. applies the replacement to a **scratch copy** of the app, and re-runs the
   test several times inside a Docker sandbox;
5. only if every repetition passes, writes a unified diff and a Markdown report.

**What it deliberately does not do.** It never edits the user's test file and
never commits anything (`cli/main.py::_report_result` prints
"Your test file has NOT been modified and nothing was committed"). It only
produces a `repair.diff` for a human to review and `git apply`.

**Problem it solves.** When a front-end change renames a `data-testid`, role
name, label, etc., tests fail on locator timeouts rather than real regressions.
The tool automates the diagnosis and the one-line fix, while treating the model
as an untrusted proposer: the model can only *choose* from a narrow, validated
patch vocabulary, and a repair is accepted only after it passes repeated real
runs.

**Scope (implemented).** Single-locator repairs, expressed as a replacement
for one allowlisted locator-builder call (`getByTestId`, `getByRole`,
`getByText`, `getByLabel`, `getByPlaceholder`, `getByAltText`, `getByTitle`,
`locator`, plus the chaining methods `first`, `last`, `nth`, `filter`). Up to
three ranked candidate locators are tried per diagnosis, with at most one
re-diagnosis (§6).

**Intended users.** Engineers maintaining a Playwright suite who want a
reviewable patch rather than an auto-committed change. The project also ships
an evaluation harness (benchmark of injected UI mutations and an adversarial
suite) for measuring repair quality across models.

**Primary capabilities**

| Capability | Entry point |
|---|---|
| Repair one failing test | `play-agent repair <test-file> "<test title>"` |
| Run the adversarial validation suite (no Docker/API key needed) | `play-agent eval adversarial` |
| Run the model-comparison benchmark (needs Docker + Groq) | `play-agent eval benchmark --model <a> --model <b>` |
| Smoke-test the Groq diagnoser alone | `scripts/smoke_test_groq_diagnoser.py` |

---

## 2. Technology stack

| Layer | Technology | Used for | Where |
|---|---|---|---|
| Language | Python ≥ 3.11 | The whole tool | `pyproject.toml` |
| Packaging / build | `hatchling`, `uv` | Wheel build; locked dependency resolution (`uv.lock`) | `pyproject.toml`, CI |
| CLI | `click` ≥ 8.1 | `repair` command and `eval` group | `cli/main.py`, `cli/evaluate.py` |
| LLM provider | `groq` ≥ 0.11 (default model `llama-3.3-70b-versatile`) | Diagnosis and repair-proposal calls using tool/function calling | `orchestrator/groq_diagnoser.py` |
| AST parsing | `tree-sitter` ≥ 0.23, `tree-sitter-typescript` ≥ 0.23 | Finding locator calls in test files and validating replacement expressions | `tools/patch_validation.py` |
| Sandbox | `docker` (Docker SDK for Python) ≥ 7.1 | Running Playwright and the DOM probe in an isolated container | `sandbox/container.py` |
| Persistence | `sqlite3` (standard library) | Runs and attempts | `store/store.py`, `store/schema.sql` |
| Data modelling | Python `dataclasses` | All domain/contract types | `orchestrator/states.py`, `tools/contracts.py`, … |
| In-sandbox runtime | Node.js + `@playwright/test` (inside the sandbox image) | Executing the test under repair; `tools/probe_dom.js` | image from `docker/sandbox.Dockerfile` on the CI branch (see §12) |
| Dev tooling | `pytest`, `pytest-cov`, `ruff` (line length 100) | Tests and lint | `pyproject.toml` |
| CI | GitHub Actions | Lint, unit tests, sandbox integration test | `.github/workflows/ci.yml` |

**Dependency note (confirmed).** `pydantic>=2.9` is declared in
`pyproject.toml` but **is not imported anywhere** under `src/` (verified with a
recursive search for `pydantic` / `BaseModel`). All structured types are plain
`@dataclass`es. It is an unused dependency.

**External systems.** Groq's chat-completions API (network); a Docker daemon;
the app under test (a separate repository — `Devpaul-01/fixture` is the
reference app used by the benchmark and by CI).

---

## 3. Project structure

```
play-agent/
├── pyproject.toml              # deps, console script, pytest/ruff config
├── uv.lock
├── README.md
├── docs/
│   ├── architecture.md         # design doc (Sec/ADR numbers cited in code)
│   └── checklist.md
├── scripts/
│   └── smoke_test_groq_diagnoser.py   # live Groq call against a captured report
├── src/play_agent/
│   ├── config.py               # Config.from_env(): the only reader of os.environ
│   ├── report.py               # report.md + repair.diff writer
│   ├── cli/
│   │   ├── main.py             # `play-agent` group + `repair` command; wires everything
│   │   └── evaluate.py         # `play-agent eval adversarial|benchmark`
│   ├── orchestrator/
│   │   ├── states.py           # Phase enum, Candidate, RunState, event dataclasses
│   │   ├── transitions.py      # pure function: transition(state, event) -> RunState
│   │   ├── driver.py           # run loop: performs the I/O for each phase, feeds events back
│   │   └── groq_diagnoser.py   # LLM prompts, tool schemas, response parsing, cost
│   ├── tools/
│   │   ├── contracts.py        # ToolBelt protocol + report parsing + evidence types
│   │   ├── sandboxed_tool_belt.py  # production ToolBelt over Workspace + Sandbox
│   │   ├── workspace.py        # scratch copy of the app under test
│   │   ├── patch_validation.py # tree-sitter locator discovery + expression validation
│   │   ├── component_source.py # finds component source for testids in the test
│   │   └── probe_dom.js        # in-sandbox advisory DOM probe
│   ├── sandbox/
│   │   └── container.py        # Docker container lifecycle + exec
│   ├── store/
│   │   ├── schema.sql          # runs / attempts tables
│   │   ├── models.py           # Run, Attempt, enums
│   │   └── store.py            # sqlite3 access layer
│   ├── observability/
│   │   ├── logging.py          # JSON-lines run logger
│   │   └── redaction.py        # secret/PII redaction used by the logger
│   └── eval/
│       ├── benchmark.py        # BENCHMARK_SCENARIOS
│       ├── mutations.py        # injects UI mutations into a fixture-app copy
│       ├── runner.py           # runs scenarios through the real pipeline
│       ├── metrics.py          # aggregate metrics
│       ├── adversarial.py      # attack scenarios against the validator
│       └── formatting.py       # table / JSON output
└── tests/                      # 21 test modules + tests/data (real Playwright report)
```

**Entry points**

| Entry point | Resolves to |
|---|---|
| `play-agent` (console script) | `play_agent.cli.main:cli` |
| `python -m play_agent.cli.main` | same group via the `__main__` guard |
| `scripts/smoke_test_groq_diagnoser.py` | standalone script (needs `python-dotenv`, which is **not** a declared dependency — confirmed by searching `pyproject.toml` and `uv.lock`) |

**Layering.** `cli` → `orchestrator` → `tools` → `sandbox`. The orchestrator's
`transitions.py` is pure (no I/O): `transition(state, event)` returns a new
immutable `RunState`. `driver.py` owns the loop — for the current phase it
performs the I/O (tool call or LLM call), wraps the result in an event, calls
`transition`, and repeats until the state is terminal. Under `src/`,
`config.py` is the only module that reads environment variables (the
standalone `scripts/smoke_test_groq_diagnoser.py` also reads two directly).

---

## 4. System architecture

`play-agent` is a single-process Python CLI. It has no server, no queue and no
background workers; concurrency is limited to one helper thread used for the
sandbox exec timeout (§9). External effects are confined to four boundaries:
the host filesystem (read-only except for the output directory, the SQLite
file and the log file), the Docker daemon, Groq's HTTPS API, and — inside the
container — the app under test.

### 4.1 Components

```mermaid
flowchart LR
    CLI["cli/main.py<br/>repair command"] --> CFG["config.py<br/>Config.from_env"]
    CLI --> DRV["orchestrator/driver.py<br/>Driver.run"]
    DRV --> TR["orchestrator/transitions.py<br/>transition(state, event)"]
    DRV --> DIAG["orchestrator/groq_diagnoser.py<br/>GroqDiagnoser"]
    DRV --> BELT["tools/sandboxed_tool_belt.py<br/>SandboxedToolBelt"]
    DRV --> STORE["store/store.py<br/>SQLite"]
    DRV --> LOG["observability/logging.py<br/>JSON-lines log"]
    DIAG --> GROQ[("Groq API")]
    BELT --> CON["tools/contracts.py<br/>evidence / patch / verify"]
    BELT --> WS["tools/workspace.py<br/>scratch copy of app"]
    BELT --> SB["sandbox/container.py<br/>Docker container"]
    CON --> PV["tools/patch_validation.py<br/>tree-sitter + allowlist"]
    BELT --> CS["tools/component_source.py"]
    SB --> DOCKER[("Docker daemon")]
    CLI --> REP["report.py<br/>report.md + repair.diff"]
```

| Component | Responsibility | Talks to |
|---|---|---|
| `cli.main.repair` | Parses args, builds every object, maps outcome to exit code | everything below |
| `Driver` | The only place pure state logic meets I/O; runs the loop and persists | `transition`, `GroqDiagnoser`, `ToolBelt`, `Store`, `RunLogger` |
| `transition` | Pure retry policy: candidate order, one re-diagnosis, reject | none |
| `GroqDiagnoser` | Builds prompts, forces a tool call, parses the structured reply, estimates cost | Groq SDK |
| `SandboxedToolBelt` | Owns one `PatchWorkspace` + one `Sandbox` per run; implements the three driver tools plus the optional DOM probe | `contracts`, `workspace`, `container` |
| `contracts` | Free functions: `collect_failure_evidence`, `apply_patch`, `run_verification`, `probe_live_dom` | `patch_validation`, a `SandboxExecutor` |
| `patch_validation` | Finds locator calls, assigns stable IDs, validates replacements | tree-sitter |
| `PatchWorkspace` | Scratch copy of the app; resets the target file before each candidate; produces the diff | filesystem |
| `Sandbox` | Container lifecycle and `exec_run` | Docker SDK |
| `Store` | `runs` and `attempts` tables | `sqlite3` |
| `RunLogger` | Append-only JSON-lines events, redacted | filesystem |

**Design pattern: functional core, imperative shell.** `states.py` and
`transitions.py` are immutable data plus a pure function; `Driver` is the shell.
`Driver` depends on two `typing.Protocol`s (`Diagnoser`, `ToolBelt`), which is
how `tests/test_driver.py` runs the whole loop against fakes.

### 4.2 State machine

```mermaid
stateDiagram-v2
    [*] --> COLLECTING_EVIDENCE
    COLLECTING_EVIDENCE --> DIAGNOSING: EvidenceCollected
    DIAGNOSING --> REJECTED: no candidates
    DIAGNOSING --> PROPOSING_REPAIR: candidates (max 3 kept)
    PROPOSING_REPAIR --> VALIDATING_PROPOSAL: RepairProposed
    VALIDATING_PROPOSAL --> APPLYING_PATCH: valid
    VALIDATING_PROPOSAL --> PROPOSING_REPAIR: invalid, next candidate
    VALIDATING_PROPOSAL --> DIAGNOSING: invalid, no candidates left, re-diagnosis unused
    VALIDATING_PROPOSAL --> REJECTED: invalid, nothing left
    APPLYING_PATCH --> VERIFYING: PatchApplied
    VERIFYING --> SUCCEEDED: outcome pass
    VERIFYING --> PROPOSING_REPAIR: fail or flaky, next candidate
    VERIFYING --> DIAGNOSING: fail or flaky, no candidates left, re-diagnosis unused
    VERIFYING --> REJECTED: fail or flaky, nothing left
    SUCCEEDED --> [*]
    REJECTED --> [*]
    FAILED --> [*]
```

`FAILED` is **not** reachable through `transition()`. Only `Driver` sets it,
when a step raises `ToolError` or `DiagnoserError` (§10). The two policy
constants live in `transitions.py`: `MAX_CANDIDATES_PER_DIAGNOSIS = 3` and
`MAX_RE_DIAGNOSIS_PASSES = 1`. `APPLYING_PATCH -> PatchApplied(applied=False)`
is defined in `transitions.py`, but `Driver` always emits `applied=True` for that
phase, so the branch is unreachable in production (it is exercised only by
`tests/test_transitions.py`).

`REJECTED` means "diagnosed as not repairable, or every candidate and the one
re-diagnosis failed". `FAILED` means "the run could not finish".

---

## 5. Core execution flows

### 5.1 `play-agent repair <test-file> "<title>"` end to end

```mermaid
sequenceDiagram
    participant U as User
    participant C as cli.main.repair
    participant D as Driver
    participant B as SandboxedToolBelt
    participant G as GroqDiagnoser
    participant S as Sandbox (Docker)
    participant DB as Store (SQLite)

    U->>C: test file, title, --reps, --probe-dom
    C->>C: Config.from_env()
    C->>B: enter (copy app to scratch dir, start container)
    C->>D: run(test_file, title)
    D->>DB: create_run
    D->>B: collect_failure_evidence (reads results.json on host)
    D->>G: diagnose_with_usage (forced report_diagnosis tool call)
    G-->>D: up to 3 candidates (locator_call_id + reasoning)
    loop each candidate
        D->>G: propose_repair (forced report_repair_expression)
        G-->>D: new locator expression
        D->>B: apply_patch (reset, validate, write in scratch copy)
        alt rejected by validation
            B-->>D: applied=false, reason
        else accepted
            B-->>D: applied=true, diff
            D->>B: run_verification
            loop reps
                B->>S: npx playwright test file --grep title
                S-->>B: exit code, output
            end
            B-->>D: pass / fail / flaky
            D->>DB: create_attempt + update verification
        end
    end
    D->>DB: update_run_state (terminal)
    D-->>C: DriverResult
    C->>C: write report.md and repair.diff
    C-->>U: exit 0 only if SUCCEEDED
```

Step by step, with the data that moves:

1. **Configuration** (`config.py::Config.from_env`). `PLAY_AGENT_GROQ_API_KEY`,
   `PLAY_AGENT_APP_PATH` and `PLAY_AGENT_APP_HOST` are required; a missing one
   prints `Configuration error: ...` and exits 1. `PLAY_AGENT_APP_PORT` must be
   an integer (default `3000`).
2. **Assembly** (`cli/main.py`). Builds `SandboxConfig`, opens the `Store`
   (creating the schema), constructs `GroqDiagnoser`, opens a `RunLogger` on the
   log file with the placeholder run id `"pending"`, and enters
   `SandboxedToolBelt`. Entering the belt copies the entire app directory into a
   temp dir (`PatchWorkspace`, ignoring `.git`, `test-results`,
   `playwright-report`, `__pycache__`; `node_modules` **is** copied) and starts a
   container that mounts *that copy* at `/app`. A `SandboxError` here prints
   `Sandbox error: ...` and exits 1.
3. **Run start** (`Driver.run`). Mints a `uuid4` run id, tells the logger, and
   inserts a `runs` row whose `test_identifier` is `"<test_file>::<title>"`.
4. **COLLECTING_EVIDENCE.** `contracts.collect_failure_evidence` reads the
   Playwright JSON report **on the host** (default
   `<nearest ancestor containing playwright.config.*>/test-results/results.json`),
   locates the test by spec-file *basename* and exact title, prefers the last
   non-passed result, strips ANSI escapes, and returns a frozen
   `FailureEvidence`. If `PLAY_AGENT_COMPONENT_SRC_ROOT` is set the belt also
   attaches `component_source_context`: every locator call in the test file is
   resolved against the component source and the snippets are concatenated, capped
   at 6000 characters with an explicit "further matches omitted" marker. The
   evidence is stored in `RunState.evidence` as `evidence.__dict__`.
5. **DIAGNOSING.** The driver rehydrates `FailureEvidence(**state.evidence)`,
   reads the real test file, and calls `diagnose_with_usage`. The prompt contains
   file path, title, error, stack trace, full test source, optional component
   context, and (on the re-diagnosis pass only) a note that earlier candidates
   failed. The model is forced to call `report_diagnosis`. `repairable=false`, or
   an empty list, yields zero candidates → `REJECTED` ("diagnosis reported no
   repairable candidates"). Otherwise candidates are ranked 1..n in reply order
   and `transition` keeps the first three. The `TokenUsage` of this call is held
   in `Driver._pending_usage`.
6. **PROPOSING_REPAIR.** `propose_repair` forces a `report_repair_expression`
   call and returns one expression string, stored on the current candidate.
7. **VALIDATING_PROPOSAL.** Despite the name, this phase calls
   `ToolBelt.apply_patch`, which *validates and applies*: the belt first
   `reset`s the scratch copy of the test file from the real file, then
   `validate_patch` checks the target ID and the new expression (§8), then the
   expression is spliced into the scratch copy by byte offsets and a unified diff
   (paths `a/<rel>` / `b/<rel>`) is produced. The result is also logged as a
   `diagnosis` line with `passed_validation`. If `--probe-dom` is set and the
   patch applied, an advisory DOM probe runs and is logged only.
8. **APPLYING_PATCH.** A bookkeeping step: the driver emits
   `PatchApplied(applied=True)` and increments `attempts_made`. No I/O.
9. **VERIFYING.** `run_verification` runs, inside the container with
   `cwd=/app`, `npx playwright test <path relative to app root> --grep <regex-escaped title>`
   `reps` times (default 3, from `--reps`). Exit code 0 counts as pass. All pass →
   `pass`; all fail → `fail`; mixed → `flaky`. The driver persists an `attempts`
   row (candidate rank, locator id, expression, token usage, verification outcome,
   reps, duration) and feeds the outcome to `transition`.
10. **After a failed candidate**, `transition` moves to the next candidate, or —
    once — back to `DIAGNOSING` with the candidate list cleared and
    `re_diagnosis_count` incremented, or to `REJECTED`.
11. **Terminal state.** `update_run_state` records `final_state`,
    `rejection_reason` and `updated_at`; the logger writes `run_completed`.
    On success `DriverResult.diff` / `applied_expression` come from
    `Driver._last_applied`, i.e. the *most recently applied* patch (correct because
    candidates are tried one at a time and the loop stops at the first pass).
12. **Deliverables** (`report.py::write_run_artifacts`). Writes
    `<output_dir>/<run_id>/report.md` and, only when the run succeeded and a diff
    exists, `repair.diff`. The CLI prints the outcome and exits **0 only for
    `SUCCEEDED`**; `REJECTED`, `FAILED`, configuration and sandbox errors exit 1.

### 5.2 `play-agent eval adversarial`

Runs `eval/adversarial.run_adversarial_suite()` (no Docker, no API key) and
prints an attack → blocked → layer table; exit 1 if any attack is not blocked.
It feeds attacker-chosen *expressions* to the validation layer; it does **not**
test whether injected page content can steer a real model (stated in the
command's own docstring).

### 5.3 `play-agent eval benchmark`

For each model in `--model` (repeatable) and each scenario in
`eval/benchmark.BENCHMARK_SCENARIOS`, `eval/runner.py` copies the fixture app,
applies a mutation (`eval/mutations.py`) to the copy's frontend source, and runs
the real pipeline against it; `eval/metrics.py` aggregates results and
`eval/formatting.py` prints a comparison. See §14 for an important caveat about
where the benchmark gets its failing report.

---

## 6. APIs and interfaces

`play-agent` exposes **no HTTP API and no network listener**. Its interfaces
are a CLI, a set of files it reads and writes, two forced LLM tool calls, a
Docker container, and in-process Python protocols.

### 6.1 Command-line interface

```
play-agent repair TEST_FILE_PATH TEST_TITLE
    [--reps INTEGER]        default 3     verification repetitions
    [--log-path PATH]       default $PLAY_AGENT_LOG_PATH or play_agent.log
    [--output-dir PATH]     default $PLAY_AGENT_OUTPUT_DIR or play-agent-output
    [--probe-dom]           advisory live-DOM probe, logged only

play-agent eval adversarial

play-agent eval benchmark
    [--model TEXT]...       repeatable; default $PLAY_AGENT_GROQ_MODEL
    [--reps INTEGER]        default 3
    [--work-dir PATH]       default: temp dir, deleted afterwards
    [--output PATH]         also write full results as JSON
```

* `TEST_FILE_PATH` must exist (`click.Path(exists=True)`) **and** lie inside
  `PLAY_AGENT_APP_PATH`, otherwise the belt raises `ToolError`
  ("... is not inside the app under test").
* `TEST_TITLE` must equal the title in Playwright's report exactly.
* **Exit codes.** `repair`: `0` only when the run `SUCCEEDED`; `1` for
  `REJECTED`, `FAILED`, `Configuration error`, or `Sandbox error`.
  `eval adversarial`: `1` if any attack was not blocked. `eval benchmark`: `1`
  on configuration error, duplicate `--model`, or when no scenario produced a
  result.
* **`--reps` is not range-checked** (see §14: `--reps 0` is accepted).

### 6.2 Files consumed

**Playwright JSON report** (`results.json`; default location is
`<nearest ancestor of the test file containing playwright.config.*>/test-results/results.json`,
falling back to `<test dir>/test-results/results.json`). Fields actually read by
`contracts.collect_failure_evidence`:

```
suites[].file                       matched by basename only
suites[].suites[]                   walked recursively
suites[].specs[].title              exact match against TEST_TITLE
specs[].tests[].results[]           last non-passed/non-skipped result, else last result
results[].error.message / .stack    ANSI escapes stripped
results[].attachments[].name/path   first name starting "screenshot" / "trace"
```

A real captured report lives at `tests/data/playwright_real_failed_report.json`
and is used by the tests.

**Test source** (`Path(evidence.test_file_path).read_text()`), and, when
configured, `*.tsx` files under `PLAY_AGENT_COMPONENT_SRC_ROOT`.

### 6.3 Files produced

| Artifact | Path | Written by |
|---|---|---|
| Report | `<output_dir>/<run_id>/report.md` | `report.write_run_artifacts` (always) |
| Diff | `<output_dir>/<run_id>/repair.diff` | same, only on success with a diff |
| Database | `PLAY_AGENT_DB_PATH` (default `play_agent.sqlite3`) | `Store` |
| Run log | `--log-path` / `PLAY_AGENT_LOG_PATH` (default `play_agent.log`), appended | `RunLogger` |
| Sandbox output dir | `tempfile.mkdtemp(prefix="play-agent-<run>-")`, mounted at `/output` | `Sandbox`; **never deleted** by the tool |

`repair.diff` uses `a/<path>` / `b/<path>` headers relative to the app root, so
`git apply repair.diff` from that root applies it.

### 6.4 LLM interface (Groq chat completions)

Two calls, each forced to a single function via `tool_choice`. No sampling
parameters (temperature, max tokens, seed) are set — provider defaults apply.
Client options: `max_retries=3`, `timeout=30.0s`.

`report_diagnosis` — arguments:
```json
{ "repairable": true,
  "candidates": [ { "locator_call_id": "L11C11", "reasoning": "..." } ] }
```
`report_repair_expression` — arguments:
```json
{ "new_locator_expression": "page.getByTestId(\"username-field\")" }
```
Response handling: a missing tool call, wrong function name, non-JSON arguments,
or a candidate lacking a required field raises `DiagnoserError`; a missing or
non-string expression raises `DiagnoserError`. `repairable=false` returns zero
candidates (a legitimate outcome, not an error). Cost is estimated from usage
with **hard-coded** rates of $0.59 / $0.79 per million prompt / completion
tokens, regardless of the configured model.

### 6.5 In-process interfaces

```python
class Diagnoser(Protocol):                       # orchestrator/driver.py
    def diagnose_with_usage(self, evidence: FailureEvidence, test_source: str,
                            is_re_diagnosis: bool) -> DiagnosisResult: ...
    def propose_repair(self, evidence: FailureEvidence, candidate: Candidate) -> str: ...

class ToolBelt(Protocol):                        # orchestrator/driver.py
    def collect_failure_evidence(self, test_file_path, test_title) -> FailureEvidence: ...
    def apply_patch(self, test_file_path, locator_call_id, new_locator_expression) -> PatchApplyResult: ...
    def run_verification(self, test_file_path, test_title, reps: int = 3) -> VerificationResult: ...

class SandboxExecutor(Protocol):                 # tools/contracts.py
    def exec_run(self, command: list[str]) -> tuple[int, str]: ...
```

| Type | Fields |
|---|---|
| `FailureEvidence` (frozen) | `test_file_path, test_title, error_message, stack_trace, screenshot_path, trace_path, component_source_context=None` |
| `PatchApplyResult` | `applied: bool, reason: str \| None, diff: str \| None` |
| `VerificationResult` | `outcome: "pass"\|"fail"\|"flaky", reps_run: int, logs: str` |
| `DomProbeResult` | `candidate_selector, resolved, matched_count, is_visible, is_unique` |
| `Candidate` (frozen) | `rank, locator_call_id, reasoning, new_locator_expr=None` |
| `DiagnosisResult` | `candidates: tuple[Candidate, ...], usage: TokenUsage` |
| `DriverResult` | `run_id, final_phase, rejection_reason, attempts_made, diff=None, applied_expression=None` |

`probe_live_dom` is **not** part of the `ToolBelt` protocol; the driver looks it
up with `getattr(self._tools, "probe_live_dom", None)`. The protocol's
`reps: int = 3` default differs from the real belt's `reps: int | None = None`;
the driver never passes `reps`, so the belt's configured `verification_reps`
(from `--reps`) applies.

### 6.6 Sandbox interface

`Sandbox.exec_run(command) -> (exit_code, output)` runs in the container with
`workdir=/app`. Verification command:
`npx playwright test <path relative to /app> --grep <re.escape(title)>`.
The DOM probe command is `node -e <contents of probe_dom.js> <json>`, where the
JSON is `{appUrl, candidateExpression, replayActions}` and the script's last
non-blank stdout line is `{resolved, matchedCount, isVisible}`. The script
supports replay steps `goto`, `click`, `fill` and skips unknown types. The driver
never supplies replay actions, so the probe only ever sees the app's landing page.

### 6.7 Error surface

| Error | Raised by | Meaning | Driver effect |
|---|---|---|---|
| `ConfigError` | `Config.from_env` | missing/invalid env var | CLI prints, exit 1 |
| `ToolError` | `contracts`, belt | missing test file/report, report not JSON, test not found in report, file outside app, sandbox failure during verification/probe | run → `FAILED` |
| `DiagnoserError` | `GroqDiagnoser` | provider failure after retries, malformed reply | run → `FAILED` |
| `SandboxError` | `Sandbox` | Docker unreachable, image missing, start/exec failure, exec timeout | at start: CLI exit 1; during verification: wrapped in `ToolError` |
| `WorkspaceError` | `PatchWorkspace` | not a directory, used outside `with`, file missing | wrapped in `ToolError` inside `apply_patch` / `run_verification`; **not** wrapped when raised while entering the belt, so a non-directory `PLAY_AGENT_APP_PATH` ends in an uncaught traceback (confirmed by running the CLI) |
| `IllegalTransition` | `transition` | event not valid for phase / already terminal | programming error; propagates (the driver finalises the run row, then re-raises) |

---

## 7. Data architecture

Persistence is a single SQLite file with two tables, created idempotently on
every `Store(...)` construction by running `store/schema.sql`
(`CREATE TABLE IF NOT EXISTS`). There is no migration mechanism and no schema
version — **changing the schema for an existing database file is unsupported by
the code** (Unknown: intended migration strategy).

### 7.1 Tables

**`runs`** — one row per `Driver.run()`.

| Column | Type / constraint | Notes |
|---|---|---|
| `id` | `TEXT PRIMARY KEY` | `uuid4` minted by the driver |
| `test_identifier` | `TEXT NOT NULL`, indexed | `"<test_file_path>::<test_title>"` |
| `repo_commit_ref` | `TEXT` | **never written** by any code path (always NULL) |
| `created_at` | `TEXT NOT NULL` | ISO-8601 UTC |
| `updated_at` | `TEXT NOT NULL` | schema comment says "bumped on every state transition"; code only updates it **once, at the terminal state** |
| `final_state` | `TEXT CHECK IN ('succeeded','failed','rejected','cancelled')` | NULL while running; `'cancelled'` is **never written** |
| `rejection_reason` | `TEXT` | holds the reason for both `rejected` and `failed` |

**`attempts`** — one row per candidate that reached verification.

| Column | Type / constraint | Notes |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | |
| `run_id` | `TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE`, indexed | |
| `candidate_rank` | `INTEGER NOT NULL` | 1..3 |
| `attempt_kind` | `CHECK IN ('candidate','re_diagnosis')` | the driver only ever writes `'candidate'` |
| `diagnosis_reasoning` | `TEXT` | model's reasoning |
| `patch_locator_call_id`, `patch_new_locator_expr` | `TEXT` | the patch |
| `verification_outcome` | `CHECK IN ('pass','fail','flaky')` | |
| `verification_reps` | `INTEGER` | |
| `token_usage_prompt`, `token_usage_completion` | `INTEGER` | diagnosis-call usage, see below |
| `estimated_cost_usd` | `REAL` | |
| `state_entered_at` | `TEXT NOT NULL` | set when the `Attempt` object is constructed, i.e. **after** verification finished |
| `state_duration_ms` | `INTEGER` | verification wall time |

Relationship: `runs 1 — N attempts`, enforced with `PRAGMA foreign_keys = ON`
(set in the schema script and again on each connection).

### 7.2 Lifecycle and ownership

* The `runs` row is inserted at the start of `Driver.run`. It is updated only
  when the run reaches a terminal phase (including `FAILED`; for unexpected
  exceptions the driver finalises the row before re-raising). A hard crash
  therefore leaves a row with `final_state` NULL.
* An `attempts` row is created at the end of the `VERIFYING` step
  (`create_attempt`, then `update_attempt_verification`). Candidates that fail
  validation never reach verification and are **not** stored in `attempts`; they
  appear only in the JSON-lines log.
* Rows are never deleted or pruned by the application; retention is unmanaged
  (Unknown: any retention policy — a schema comment refers to one, no code
  implements it).
* The sandbox output directory and the scratch workspace are the only other
  state. The scratch workspace is removed on exit; the output directory is not.

### 7.3 Transactions and consistency

Every `Store` method issues one statement and calls `commit()` immediately.
There are no multi-statement transactions, so a run is a sequence of
independently committed writes, deliberately leaving a readable partial trail
after a crash. `Store` holds one `sqlite3` connection, is documented as not
thread-safe, and is not closed by the `repair` CLI path (only the eval runner
uses `with Store(...)`).

### 7.4 Token and cost accounting (confirmed by reading `driver.py`)

`Driver._pending_usage` is set once per *diagnosis* call and copied onto
**every** attempt row created until the next diagnosis. A run with three
verified-then-failed candidates therefore stores the same token/cost figures
three times; summing `estimated_cost_usd` over attempts (as
`eval/metrics.py` does) over-counts diagnosis cost, while the
`propose_repair` calls — which return no usage — are not counted at all.

### 7.5 Caching and in-memory state

There is no cache. In-memory state is the immutable `RunState`, the driver's
`_pending_usage` and `_last_applied`, and the scratch workspace on disk. Nothing
is resumed across processes: a run cannot be continued after a crash.

---

## 8. Core business logic

### 8.1 Locator discovery and IDs (`tools/patch_validation.py::find_locator_calls`)

The test file is parsed with tree-sitter's TypeScript grammar. Every
`call_expression` whose callee is a `member_expression` and whose property name
is in `ALLOWED_LOCATOR_METHODS` becomes a `LocatableCall` with:

* `locator_call_id = "L{line}C{column}"` of the call's **start position**, both
  1-based (`str(start_point[0] + 1)`, `str(start_point[1] + 1)`), e.g.
  `L11C11` for `page.getByTestId("login-username")` in the fixture's
  `tests/auth.spec.ts`;
* `start_byte` / `end_byte` of the call and its `source_text`.

Because the ID is only the *start* position, every call in one chain shares it
(`page.getByRole("a").filter({...})` and its inner `page.getByRole("a")` both
start at the same character). The visitor is pre-order and
`resolve_locator_call` returns the first match, so an ID always resolves to the
**outermost allowlisted call in the chain**; replacing it replaces the whole
chain up to that call. IDs are derived from the pristine file, which is why the
workspace is reset before every candidate (§8.3).

### 8.2 Replacement validation (`validate_new_locator_expression`)

The proposed expression is wrapped as `(<expr>);`, parsed, rejected if the tree
`has_error`, and the first statement's parenthesised expression is validated by
`_validate_call_chain`, recursing down the receiver chain:

| Method(s) | Accepted arguments |
|---|---|
| `getByTestId`, `getByText`, `getByLabel`, `getByPlaceholder`, `getByAltText`, `getByTitle`, `locator` | exactly one string literal (quoted string, or template string with no `${}`) |
| `getByRole` | a string literal, optionally followed by one object literal |
| `filter` | exactly one object literal |
| `nth` | exactly one numeric literal |
| `first`, `last` | no arguments |
| anything else (`click`, `evaluate`, `eval`, …) | rejected: `method '<name>' is not allowlisted` |

Object-literal rule (`_validate_safe_object_literal`): every `pair`'s **value**
must be a string, number, `true`, `false`, `null`, a substitution-free template
string, a regex literal, a nested safe object, or an array of safe values.
Calls, identifiers and nested locators as values are rejected. Option **keys**
are not restricted.

The chain's root must be an identifier or a bare call. `await …`,
`this.page…` and member-expression roots are rejected.

**Known gaps in this validator (all reproduced by calling it directly; see
§11.2 and §14):** the root identifier is not required to be `page`; only the
first statement of the wrapped input is examined; and object-literal members
that are not `pair`s (spread, shorthand, getters/methods) are skipped, with
computed keys unchecked.

### 8.3 Patch application (`contracts.apply_patch` via `SandboxedToolBelt.apply_patch`)

1. `PatchWorkspace.reset(test_file)` copies the **real** test file over its copy
   in the scratch directory, so each candidate starts from pristine text.
2. `validate_patch(source, id, expr)` = resolve the ID (else
   `locator_call_id '<id>' not found (file may have changed)`), then §8.2.
3. On success the source is spliced by byte range:
   `source[:start] + expr + source[end:]`, written to the scratch copy.
4. The belt replaces the helper's diff with `PatchWorkspace.diff()`, which uses
   `a/<rel>` and `b/<rel>` headers relative to the app root.

The user's file is only ever read.

### 8.4 Retry policy (`orchestrator/transitions.py`)

* Keep at most **3** candidates per diagnosis, in the model's order.
* A candidate "fails" if validation rejects it **or** verification returns
  `fail` or `flaky`.
* After the last candidate fails, run **one** re-diagnosis (same evidence, plus a
  prompt note that earlier candidates failed; the candidate list is cleared).
* After that, reject: `exhausted N candidate(s) and M re-diagnosis pass(es)
  without a verified fix`.

Worst case is therefore 2 diagnosis calls, up to 6 repair proposals, and up to
6 verifications.

### 8.5 Verification semantics (`contracts.run_verification`)

For each of `reps` runs the sandbox executes the patched file filtered by the
regex-escaped title; exit code 0 = pass. `pass` requires **all** reps to pass,
`fail` means all failed, otherwise `flaky`. Flaky is treated exactly like fail by
the state machine. Reps run sequentially and do not stop early.

### 8.6 Evidence and component-source resolution

`collect_failure_evidence` is described in §5.1 step 4. Component-source
resolution (`tools/component_source.py`) is purely textual:

* `getByTestId("x")` → look for `data-testid="x"` (exact), or a
  `` data-testid={`prefix${…}`} `` template whose static prefix is a prefix of `x`.
* `getByRole(…, { name: "n" })`, `getByText/Label/Placeholder/AltText/Title("n")`
  → substring match of `n` on a line.
* Searches `*.tsx` under the configured root, returns the matching line ±3 lines.
* All locator calls in the test file are resolved (not only the failing one),
  formatted as `# <id>: <call text>` / `# <file>:<lines>` / snippet, and capped at
  6000 characters.

**Consequence worth knowing (potential, by code reading):** resolution searches
for the value the *test currently uses*. After a `data-testid` rename, the stale
value no longer exists in the source, so the failing locator typically resolves
to nothing and contributes no context; locators that still match do. The
diagnosis prompt lists test source verbatim and never otherwise states the
`L<line>C<col>` ID scheme, so the `# <id>:` header lines in this context block
are the only place IDs appear. How reliably a real model derives the right ID
from that is **Unknown** (this repository's tests use fakes; the CI end-to-end
test uses a scripted diagnoser that computes the ID itself).

### 8.7 Prompts (`groq_diagnoser.py`)

Diagnosis prompt = instructions + test file path + title + error message + stack
trace + full test source + optional component context + optional re-diagnosis
note + "report `repairable=false`" guidance. Repair prompt = test title, error,
candidate ID and reasoning, optional component context, and the allowlist and
literal-only rules. All evidence text is interpolated unescaped into the prompt.

### 8.8 Evaluation logic (`eval/`)

* **Mutations** (`mutations.py`): `ATTRIBUTE_RENAME` (regex-replaces exactly one
  `data-testid="…"`; refuses 0 or >1 matches) and `ELEMENT_REMOVAL` (strips the
  attribute). DOM-restructure and sibling-reorder are not implemented.
* **Scenarios** (`benchmark.BENCHMARK_SCENARIOS`, 4): rename `login-username`,
  rename `login-submit` (both in `auth.spec.ts`, test "logs in with valid
  credentials and lands on the tasks page"), rename `task-form-submit`, and
  remove `task-title-input` (the last two in `task-form.spec.ts`, test "creates
  a new task and lands back on the list with it visible").
* **Runner** (`runner.py`): per model and scenario, copies the whole fixture app,
  applies the mutation to the copy's `frontend/src`, builds a belt on the copy and
  runs a `Driver` (no logger, no probe). Setup, mutation and `SandboxError`
  failures are recorded per scenario and excluded from metrics.
* **Metrics** (`metrics.py::compute_metrics`): `success_rate`,
  `false_repair_rate` (among successes; a success on `ELEMENT_REMOVAL` is always
  false; otherwise false unless the applied expression **contains**
  `correct_repair_testid`), `correct_rejection_rate` (only for removal scenarios),
  `candidates_tried_per_success`, `re_diagnosis_rate`, `total_cost_usd`,
  `mean_latency_ms`.

Caveats on these metrics are in §14.

---

## 9. Background processing and concurrency

**There are no queues, workers, schedulers or event handlers.** One CLI
invocation is one synchronous run in one process. The items below are the only
concurrency-related mechanisms in the code.

| Mechanism | Where | Purpose |
|---|---|---|
| One helper thread per `exec_run` | `sandbox/container.py` | Lets the caller stop waiting after `timeout_seconds` (default 120) |
| Polling loop, 0.1 s steps, 10 s cap | `Sandbox._wait_until_running` | Avoids exec racing the container's init (a bug first caught by the real-Docker CI job, per the code comment) |
| `with` blocks | `SandboxedToolBelt`, `Sandbox`, `PatchWorkspace`, `RunLogger`, `Store` | Deterministic cleanup of container, scratch dir, log handle, DB handle |
| SDK retries | `Groq(max_retries=3, timeout=30.0)` | Transient provider failures |

**Idempotency.** None. Each `repair` mints a fresh `uuid4` run id, a fresh
scratch copy and a fresh container; re-running the same test creates an
independent run. Nothing is deduplicated, and a run cannot be resumed.

**Retries.** Only the LLM SDK retries (3 times, at the HTTP layer; malformed
*content* from the model is **not** retried — it raises `DiagnoserError`
immediately). Docker calls are never retried. Candidate/re-diagnosis iteration
(§8.4) is retry *policy*, not error recovery.

**Concurrency control — what is and is not there.**

* *No run-level lock.* The `Store` docstring and design doc refer to a lock keyed
  on test identifier; a search of `src/` for `threading`, `Lock`, `filelock`,
  `fcntl` finds none (confirmed). Two simultaneous runs against the same test are
  not prevented or serialised.
* *Isolation that does exist.* Each run owns its scratch workspace and its
  container, so concurrent runs do not share files. Each container has its own
  network namespace, so the fixture's own servers (ports 4000/5173 *inside* the
  container) do not collide across runs.
* *Shared resources.* Concurrent processes would share the SQLite file (SQLite's
  own file locking applies), the default log file (appended; lines carry the
  `run_id`) and the default output directory (each run writes under its own
  `<run_id>/` subdirectory).
* *Within a process.* `Store` is documented as not thread-safe; the eval runner
  executes scenarios sequentially.

**Race-condition prevention that does exist**

1. `_wait_until_running` before the first exec (container start race).
2. `PatchWorkspace.reset()` before every candidate, so a previous candidate's
   edit can never leak into the next one.
3. Locator IDs are re-resolved against the freshly reset file on every
   `apply_patch`, and a missing ID is reported as "file may have changed".

---

## 10. Error handling and reliability

### 10.1 Failure matrix

| Situation | Detected by | Result |
|---|---|---|
| Test file path does not exist | `click.Path(exists=True)` | Click usage error (exit 2), nothing else runs |
| Test file outside `PLAY_AGENT_APP_PATH` | belt `_relative_test_path` | `ToolError` → run `FAILED` |
| Missing required env var / non-integer port | `Config.from_env` | `Configuration error: …`, exit 1 |
| `PLAY_AGENT_APP_PATH` not a directory | `PatchWorkspace.__enter__` | **Uncaught `WorkspaceError` traceback** (confirmed) |
| Docker daemon unreachable / image missing / container fails to start | `Sandbox` | `Sandbox error: …`, exit 1 |
| Report file missing, not JSON, or test not in it | `collect_failure_evidence` | `ToolError` → `FAILED` |
| Groq outage, auth or model error (e.g. 404 `model_not_found`) | `GroqDiagnoser` after 3 retries | `DiagnoserError` → `FAILED`, reason text includes the provider error |
| Model returns no/wrong tool call, bad JSON, or missing fields | `GroqDiagnoser` | `DiagnoserError` → `FAILED` (no app-level retry) |
| Model says not repairable, or no candidates | state machine | `REJECTED` |
| Proposed expression/ID fails validation | `validate_patch` | candidate skipped; `REJECTED` only after retries exhausted |
| Patched test fails or is flaky | `run_verification` | candidate skipped, same policy |
| Sandbox exec error or timeout during verification | `Sandbox` → `ToolError` | run `FAILED` (not a "fail" outcome) |
| Anything else (programming error, `IllegalTransition`, SQLite error) | `Driver` generic handler | run row finalised as `failed`, original exception **re-raised** (traceback at the CLI) |

### 10.2 Reliability properties

* **Fail closed.** A repair is reported as success only after a passing
  verification. The user's file is never written, so a failed or crashed run has
  no side effect on the repository.
* **Teardown.** Container removal (`remove(force=True)`, `APIError` swallowed),
  scratch-dir removal and log/DB handle closing are in `__exit__`/`finally`
  paths. *Exception (potential, by code reading):* if `Sandbox._start()` raises
  after the container has been created — e.g. `_wait_until_running` times out —
  `__exit__` is not invoked for a failed `__enter__`, so that container is not
  removed. The temp **output directory** is never removed by design.
* **Audit trail.** Every tool call, diagnosis, state transition and the final
  outcome are appended to the JSON-lines log, and the DB row is finalised even
  on unexpected exceptions.
* **Partial failures.** A flaky verification is treated as failure of that
  candidate; the run continues with the next one. A hard exec error aborts the
  whole run instead.

### 10.3 Timeouts

| Timeout | Value | Behaviour |
|---|---|---|
| Groq request | 30 s, 3 retries | then `DiagnoserError` |
| Sandbox exec | 120 s (`SandboxConfig.timeout_seconds`) | raises `SandboxError`, but see below |
| Container ready | 10 s | `SandboxError` |

**The exec timeout does not bound wall-clock time (confirmed).** `exec_run`
submits the Docker call to a `ThreadPoolExecutor` used as a context manager;
leaving the `with` block waits for the worker thread. In a test with a 1 s limit
and a command that takes 4 s, the `SandboxError` was raised after **4.0 s**. A
truly hung command would therefore still block the caller. Separately, because a
timed-out rep raises rather than returning "fail", a legitimately slow
verification (the fixture starts two servers per run, against a 120 s budget)
aborts the run as `FAILED`.

**`--reps 0` verifies nothing (confirmed at the function level).**
`run_verification(reps=0)` returns `outcome="pass"` with `reps_run=0` and never
calls the sandbox, because `all([])` is true; the CLI option has no minimum.

### 10.4 Recovery

There is no recovery or resume. After a crash, the `runs` row may remain with a
NULL `final_state`, and the scratch directory may remain in the OS temp
location. Re-running starts from scratch.

---

## 11. Security

### 11.1 Threat model implied by the code

`play-agent` is a local developer tool: there is no authentication or
authorisation layer, no listener, and no multi-user concept. The meaningful
trust boundary is between **untrusted text** and **code that gets executed**.

* **Untrusted inputs to the model:** the Playwright error message and stack
  trace, the full test source, and component source text. All are interpolated
  into prompts without escaping (§8.7). Page content can reach the model
  indirectly through error messages (e.g. element text in a failure).
* **What the model controls:** only the *ID* of a locator call and the text of a
  replacement expression. That text is written into a test file that is then
  **executed by Playwright inside the sandbox**, and (with `--probe-dom`) passed
  to `new Function(...)` inside the sandbox by `probe_dom.js`.
* **Mitigation layers, in order:** forced single-function tool calls →
  tree-sitter allowlist validation (§8.2) → execution only inside a Docker
  container → repeated verification → a human reviews `repair.diff` before it
  touches the real repository.

### 11.2 Validator assessment (the layer most security claims rest on)

Confirmed by calling `validate_new_locator_expression` directly:

| Input (shape) | Result | Expected by design? |
|---|---|---|
| `page.evaluate("1")`, `…getByText("a").click()`, `await …`, `this.page…` | rejected | yes |
| call or nested locator as an option value | rejected | yes |
| `page.getByText("a")); foo(); expect(page.getByText("b")` (extra statements) | **accepted** | no — only the first statement is checked |
| `page.getByRole("button", { [foo()]: "x" })` (computed key) | **accepted** | no — keys are not validated |
| `page.getByRole("button", { ...x })`, `{ name }`, `{ get name() {…} }` | **accepted** | no — non-`pair` members are skipped |
| `evil.getByText("a")`, bare `getByText("a")` | **accepted** | questionable — root identifier is not pinned to `page` |

Because `apply_patch` writes the **raw** `new_locator_expression` (not the parsed
first statement) into the test file, an accepted multi-statement string can place
extra code in the patched test when the surrounding source supplies matching
parentheses (e.g. inside `expect(...)`). Whether a given model output can
actually exploit this was **not** demonstrated; the validator-level acceptance is
what was confirmed. The adversarial suite (`eval/adversarial.py`, 6 scenarios)
does not include any of these shapes, and its `expected_blocking_layer` field is
**never compared** with where an attack was actually blocked — a scenario passes
if it is blocked for any reason.

Impact is bounded by the sandbox (§11.3) and by the verify-then-human-review
flow, but the stated property that the model can emit only a narrow set of
locator expressions does not currently hold.

### 11.3 Sandbox

`Sandbox._start` creates one container per run with: `cap_drop=["ALL"]`,
`security_opt=["no-new-privileges"]`, `nano_cpus` = 2 CPUs, `mem_limit="2g"`,
`tty`/`stdin_open`, label `play-agent-run-id`, working dir `/app`, and
**only** `APP_UNDER_TEST_URL` in its environment (the Groq key is never passed in
— confirmed by reading the `environment=` argument). Mounts: the **scratch copy
of the app** at `/app` (rw) and a fresh temp directory at `/output` (rw). The
user's real checkout is not mounted.

Deviations from what the module docstring promises:

| Docstring (Sec10) | Code |
|---|---|
| "mounts restricted to the test file path and the Playwright output directory" | the whole app copy is mounted, including `node_modules` and any `.env`-style files inside the app directory |
| "network egress restricted to the app-under-test host" | `network_mode="bridge"` with `host.docker.internal → host-gateway`; **no egress filtering**, so the container can reach the internet and the Docker host |
| (not stated) | no read-only root filesystem, no PID limit, default seccomp/AppArmor profile; the user inside the container is whatever the image defines (**Unknown** for custom images) |

Teardown removes the container with `force=True`; the Docker daemon access the
tool requires is itself highly privileged on the host.

### 11.4 Secrets and data handling

* **Secrets management.** The only secret is `PLAY_AGENT_GROQ_API_KEY`, read
  from the process environment by `Config.from_env` and passed only to the Groq
  client constructor (`cli/main.py`, `cli/evaluate.py`). It is not logged,
  written to the DB, or forwarded to the container. The key is a plain
  dataclass field, so printing a `Config` would reveal it; nothing in `src/` does.
  The CLI does **not** load `.env` files.
* **Data sent to a third party.** The test file's full source, the error
  message, stack trace and matched component source are sent to Groq's API.
* **Logging and redaction.** `observability/redaction.py` is a *size and noise*
  control, not a secret scanner: it replaces known bulky fields (`stack_trace`,
  `logs`, `source`, `diff`, …) and any string over 200 characters with a
  reference descriptor. `RunLogger.diagnosis(...)` is explicitly **not
  redacted**, so the model request/response summaries — which can carry error
  text and component source — are written to the log verbatim. The log file is
  plain text, appended, created with default permissions, in the working
  directory by default, with no rotation.
* **Input validation outside the validator.** `TEST_TITLE` is regex-escaped
  before being used in `--grep`; commands are passed to Docker as argument
  lists (no shell); file paths are required to resolve inside the app root
  (`ToolError` otherwise). The DOM probe passes its parameters as a single JSON
  argument to `node -e`.

---

## 12. Configuration and deployment

`play-agent` is a developer CLI; there is no service to deploy. "Deployment" is
installing the package, providing a sandbox image, and pointing it at a
Playwright project.

### 12.1 Environment variables

All are read in `config.py::Config.from_env` (the CLI does not load `.env`).
Values are never documented here.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `PLAY_AGENT_GROQ_API_KEY` | **yes** | — | Groq API credential |
| `PLAY_AGENT_APP_PATH` | **yes** | — | Root of the Playwright project; the test file must be inside it; copied to the scratch workspace |
| `PLAY_AGENT_APP_HOST` | **yes** | — | Host name of the app under test; `localhost`, `127.0.0.1`, `0.0.0.0` are rewritten to `host.docker.internal` for the container |
| `PLAY_AGENT_APP_PORT` | no | `3000` | Port of the app under test; must be an integer |
| `PLAY_AGENT_GROQ_MODEL` | no | `llama-3.3-70b-versatile` on `main` | Model id (see note) |
| `PLAY_AGENT_SANDBOX_IMAGE` | no | `play-agent-sandbox:latest` | Docker image for the sandbox |
| `PLAY_AGENT_DB_PATH` | no | `play_agent.sqlite3` | SQLite file |
| `PLAY_AGENT_LOG_PATH` | no | `play_agent.log` | JSON-lines run log (overridable by `--log-path`) |
| `PLAY_AGENT_OUTPUT_DIR` | no | `play-agent-output` | Where `report.md` / `repair.diff` go (overridable by `--output-dir`) |
| `PLAY_AGENT_COMPONENT_SRC_ROOT` | no | unset | Frontend source root; enables component-source context in prompts |

> **Model default.** On `main` the default is `llama-3.3-70b-versatile`, which
> Groq answered with `404 model_not_found` for the key used in the project's CI
> (the error surfaces as a `FAILED` run with the provider message).
> `scripts/smoke_test_groq_diagnoser.py` defaults to `openai/gpt-oss-120b`. The
> branch `ci/e2e-sandbox-verification` changes the default to that model and
> updates the hard-coded cost rates (§6.4).

`PLAY_AGENT_APP_HOST` / `_PORT` only feed the container's `APP_UNDER_TEST_URL`
variable and the optional DOM probe. Verification itself runs the project's own
`npx playwright test`; in the fixture app that starts its own servers inside the
container (`webServer` in `playwright.config.ts`) with a hard-coded `baseURL` of
`http://localhost:5173`, so the host/port variables do not change where those
tests point.

### 12.2 Install and local development

```
uv sync --all-extras                     # runtime + dev deps from uv.lock
uv run play-agent --help
uv run pytest tests/ --ignore=tests/test_container_integration.py   # no Docker needed
uv run pytest tests/test_container_integration.py                   # needs Docker
uv run ruff check src tests
```

The wheel is built with `hatchling` (`packages = ["src/play_agent"]`); the
console script is `play-agent = play_agent.cli.main:cli`. `pytest` is configured
with `pythonpath = ["src"]`, so tests run without installing the package.

### 12.3 Requirements on the host

* Python ≥ 3.11 and a reachable Docker daemon (`docker.from_env()`).
* The sandbox image must exist locally, and must provide Node, `npx` and a
  Playwright install matching the app's `@playwright/test` version, and must stay
  running when started detached with a TTY.
* The app's Playwright config must write a JSON report to
  `test-results/results.json` (the default the tool looks for), and the failing
  run must already have produced it — `play-agent` does **not** run the failing
  test itself.
* The scratch workspace copies the app **including `node_modules`**; the copied
  dependencies run on Linux inside the container, so dependencies installed on
  another OS may not work (**potential**, not verified).

### 12.4 Sandbox image

`main` contains no Dockerfile for `play-agent-sandbox:latest` (the README only
names the image). The branch `ci/e2e-sandbox-verification` adds
`docker/sandbox.Dockerfile` (base `mcr.microsoft.com/playwright:v<version>-noble`,
`WORKDIR /app`, `CMD ["sleep","infinity"]`, version supplied by a build arg). In
CI it builds successfully against the fixture's resolved Playwright version and
passes a `node --version` / `npx playwright --version` smoke check.

### 12.5 CI/CD

| Workflow | Jobs | Notes |
|---|---|---|
| `.github/workflows/ci.yml` (on `main` and PRs) | `test`: `ruff check src tests` + unit tests excluding the container test; `integration`: `tests/test_container_integration.py` on a Docker-enabled runner | The integration job exercised the real container path |
| `.github/workflows/e2e.yml` (branch `ci/e2e-sandbox-verification`) | build sandbox image, prepare a mutated fixture copy, produce a failing report, run `tests/e2e`, optionally run the real CLI against Groq when the `PLAY_AGENT_GROQ_API_KEY` repository secret exists | See §13.3 for its status |

There is no release, packaging or deployment pipeline (**Unknown** whether the
package is published anywhere).

---

## 13. Testing

### 13.1 Strategy

* **Unit tests with fakes.** `Driver` depends on the `Diagnoser` and `ToolBelt`
  protocols, so `tests/test_driver.py` exercises the whole loop without Docker or
  an API key. `Sandbox` is tested with a mocked Docker client; the pure state
  machine, validator, store and report writer are tested directly.
* **A real captured report.** `tests/data/playwright_real_failed_report.json` is
  an actual Playwright JSON report used to test evidence extraction.
* **One real-Docker test module.** `tests/test_container_integration.py`
  (4 tests) runs the real sandbox against `python:3.11-slim`; it needs a Docker
  daemon and is excluded from the unit job.
* **Adversarial suite** (`eval/adversarial.py`, also `play-agent eval adversarial`)
  — 6 scenarios against the validation layer, no Docker or API key.
* **Benchmark harness** (`play-agent eval benchmark`) — quality measurement
  across models, needs Docker and Groq.
* **End-to-end CI test** (branch `ci/e2e-sandbox-verification`, §13.3).

### 13.2 Test modules

Counts are the number of `def test_` functions found by search (parametrised
cases not expanded); the unit run (everything except the Docker module) passed
275 tests when run for this document.

| Module | Tests | Subject |
|---|---|---|
| `test_driver.py` | 23 | run loop, persistence, failure paths |
| `test_contracts.py` | 31 | evidence extraction, patch application, verification, DOM probe |
| `test_sandboxed_tool_belt.py` | 23 | belt wiring, reps, workspace/sandbox integration (mocked) |
| `test_groq_diagnoser.py` | 21 | prompts, tool-call parsing, errors, usage/cost |
| `test_transitions.py` | 18 | state machine and retry policy |
| `test_patch_validation.py` | 15 | locator discovery and expression validation |
| `test_metrics.py` | 15 | benchmark metrics |
| `test_workspace.py` | 14 | scratch copy, reset, diff |
| `test_eval_cli.py` | 14 | `eval` commands |
| `test_cli.py` | 13 | `repair` command and exit codes |
| `test_adversarial.py` | 12 | adversarial suite |
| `test_sandbox_container.py` | 11 | `Sandbox` with a mocked Docker client |
| `test_report.py`, `test_store.py` | 10, 10 | report writer; SQLite layer |
| `test_component_source.py`, `test_redaction.py` | 9, 9 | source resolution; log redaction |
| `test_mutations.py`, `test_run_logger.py`, `test_runner.py` | 8, 8, 8 | eval mutations; JSON-lines logger; benchmark runner |
| `test_config.py` | 4 | env parsing and defaults |
| `test_container_integration.py` | 4 | real Docker |

**Coverage gaps relative to §14 (confirmed absent by reading the modules'
subjects and by the validator probes in §11.2):** nothing asserts the validator
rejects multi-statement input, computed keys, spread/shorthand/getter members or
non-`page` roots; nothing covers `--reps 0`; nothing verifies the exec timeout
bounds wall-clock time. Every test below the CLI level uses fakes or mocks for
the LLM; the first test that runs production code against the real fixture app
is the E2E test below.

### 13.3 End-to-end test and its status

Files (branch `ci/e2e-sandbox-verification`): `docker/sandbox.Dockerfile`,
`scripts/e2e_prepare_fixture.py`, `tests/e2e/test_sandbox_e2e.py`,
`.github/workflows/e2e.yml`.

Flow: check out `Devpaul-01/fixture`, install its dependencies, build the
sandbox image with the fixture's Playwright version, copy the fixture and rename
`login-username` → `username-field` in the copy's `LoginPage.tsx`, run the
now-failing test on the runner to produce `test-results/results.json`, then run
three tests that drive the real `Driver` + `SandboxedToolBelt` + Docker with a
scripted diagnoser (so no API key): a correct repair must succeed; a wrong
locator must be rejected; a disallowed expression must be rejected before
verification. An optional last step runs the real CLI against Groq.

**Status when this document was written.**

* The sandbox image builds and passes its smoke check. The target test passes
  unmutated in the baseline step, and the mutated copy fails on a stale locator
  as intended.
* An earlier run reported success only because the workflow piped commands
  through `tee` without `pipefail`, masking failures; that was fixed. With
  honest exit codes the e2e step **fails**: in the run logs inspected, the
  correct-repair test ended `REJECTED` ("exhausted 1 candidate(s) and 1
  re-diagnosis pass(es) without a verified fix"), i.e. verification inside the
  container did not pass. The **cause has not been established.** The whole e2e
  step completed in under 18 s, which points at the container run failing
  quickly rather than the repair being wrong. The sandbox's output is not
  persisted anywhere (§14, item 13), so it was not visible; the test now prints
  it on failure. An unverified hypothesis worth checking first: the container
  drops all capabilities (`cap_drop=ALL`) and runs the image's default user
  against bind mounts owned by the runner's UID, so writes such as
  Playwright's `test-results/` may be denied.
* The Groq step, when a secret was present, failed with `404 model_not_found`
  for `llama-3.3-70b-versatile` (§12.1), independent of the above.
* The fixture's *full* suite has two failing tests on CI
  (`auth.spec.ts` "full flow…" — a strict-mode violation, `getByRole('link',
  { name: 'New Task' })` resolves to 2 elements — and `statelessness.spec.ts`).
  These are fixture issues, unrelated to `play-agent`; the workflow now runs the
  full suite as informational and only requires the target test to pass.

### 13.4 Running the tests

```
uv run pytest tests/ --ignore=tests/test_container_integration.py -v   # unit
uv run pytest tests/test_container_integration.py -v                   # Docker
uv run play-agent eval adversarial                                     # no Docker/key
uv run ruff check src tests
```
For the E2E test locally: `PLAY_AGENT_E2E=1`, `E2E_APP_PATH=<mutated fixture
copy that already has a failing test-results/results.json>`, and the sandbox image
built as in §12.4.

---

## 14. Limitations and technical debt

**Confirmed** = reproduced by running code or CI. **Code-reading** = established
from the source but not exercised.

### 14.1 Correctness and security gaps

| # | Finding | Evidence |
|---|---|---|
| 1 | Validator accepts multi-statement input, computed keys, spread/shorthand/getter members in option objects, and non-`page` roots (§11.2) | Confirmed |
| 2 | `--reps 0` yields `pass` without running anything | Confirmed (function level); CLI has no minimum |
| 3 | Sandbox exec timeout does not bound wall-clock time | Confirmed (4.0 s on a 1 s limit) |
| 4 | Non-directory `PLAY_AGENT_APP_PATH` crashes with a traceback | Confirmed |
| 5 | Sandbox does not match its stated isolation (whole app mounted; unfiltered bridge network) | Code-reading |
| 6 | Adversarial suite ignores `expected_blocking_layer`; scenarios pass if blocked for any reason; none cover #1 | Code-reading |
| 7 | Evidence is matched to a test by spec **basename** and the first matching title, so same-named specs in different folders are ambiguous | Code-reading |
| 8 | A passing/empty last result in the report yields evidence with an empty error message rather than an error | Code-reading |

### 14.2 Reliability and operability

| # | Finding | Evidence |
|---|---|---|
| 9 | A container whose start fails after creation (e.g. not "running" within 10 s) is not removed; temp output and scratch directories can accumulate | Code-reading |
| 10 | No run lock, although docs refer to one; `Store` is never closed on the `repair` path | Confirmed by search / code-reading |
| 11 | A timed-out or errored verification rep fails the whole run rather than counting as a failed attempt | Code-reading |
| 12 | The e2e verification step currently fails in CI and its cause is unknown (§13.3) | Confirmed (CI) |
| 13 | Verification output (`VerificationResult.logs`) is never persisted: redacted in the log, absent from the DB and `report.md` — hard to debug a rejected run | Confirmed by search; hit directly while debugging CI |
| 14 | The validator's rejection reason is not carried into `rejection_reason`; users see only "exhausted N candidate(s)…" (reason is only in the log) | Confirmed by the e2e run |
| 15 | Provider errors with malformed *content* are not retried at the application level | Code-reading |

### 14.3 Data model and metrics

| # | Finding | Evidence |
|---|---|---|
| 16 | Diagnosis token/cost is copied onto every attempt of a pass; `propose_repair` usage is not tracked; rates are hard-coded and model-agnostic → `total_cost_usd` is inaccurate | Code-reading |
| 17 | `AttemptKind.RE_DIAGNOSIS`, `FinalState.CANCELLED` and `runs.repo_commit_ref` are never written, so `re_diagnosis_rate` is always 0 | Confirmed by search |
| 18 | `runs.updated_at` changes only at the terminal state; `attempts.state_entered_at` is stamped after verification ends | Code-reading |
| 19 | The "re-diagnosis" pass re-sends the same evidence plus a note — no new evidence (e.g. verification output) is added | Code-reading |
| 20 | Attempts rejected by validation are not stored in `attempts` | Code-reading |

### 14.4 Prompt and benchmark validity

| # | Finding | Evidence |
|---|---|---|
| 21 | Component-source resolution looks up the *current* test value, so a renamed `data-testid` typically resolves to nothing; locator IDs appear in the prompt only in that context block and the `L<line>C<col>` scheme is never explained | Code-reading (model behaviour **Unknown**) |
| 22 | The benchmark runner copies whatever `test-results/results.json` exists in the fixture; nothing generates a failing report per scenario, so the evidence may not match the injected mutation (or may be missing on a fresh clone) | Code-reading |
| 23 | `false_repair_rate` treats an applied expression that lacks the new testid as false even if semantically valid (e.g. a role-based locator) | Code-reading |

### 14.5 Housekeeping

* `pydantic` is declared but unused (confirmed); `python-dotenv` is used by the
  smoke script but undeclared (confirmed).
* 13 tracked files use CRLF line endings while the other 49 text files (excluding lockfiles and JSON) use LF
  (confirmed): `states.py`, `transitions.py`, `store/*`, `patch_validation.py`,
  `ci.yml`, the smoke script and several tests. There is no `.gitattributes`.
* `APPLYING_PATCH` is a no-op bookkeeping phase and `VALIDATING_PROPOSAL`
  actually applies the patch; `PatchApplied(applied=False)` is unreachable from
  the driver.
* `llama-3.3-70b-versatile` is still the default on `main` (§12.1); the cost
  rates in `groq_diagnoser.py` are for that model.
* Scope limits: Groq only; TypeScript/Playwright only; single-locator repairs;
  component-source resolution reads `*.tsx` only; no support for repairing
  locators defined in helper/fixture files outside the test file.
