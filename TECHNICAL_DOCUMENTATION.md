# play-agent — Technical Documentation

> **How this document was produced.** Every statement below was derived from the
> source in `src/play_agent/`, `tests/`, `scripts/` and `.github/`, not from the
> README. Behaviour was additionally checked by running the unit suite
> (275 tests passed), the adversarial suite (6/6 blocked), direct calls into the
> patch validator, and a real end-to-end run on GitHub Actions (see §M). Where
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
