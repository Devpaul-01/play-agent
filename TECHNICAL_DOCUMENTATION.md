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
