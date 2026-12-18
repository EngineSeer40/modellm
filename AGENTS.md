# ModeLLM: agent operating protocol

## Startup reading

1. `docs/expectation-and-conflict-management.md`, in full: how the agent works with the owner. The Supervisor and every subagent read it first.
2. This file.
3. `/home/yarg/git/hq/coordination/register.md` (imported by `CLAUDE.md`): the cross-project status board, for awareness of the other projects' status and the dependencies between them. Update ModeLLM's row, and the dependencies ModeLLM provides (D1, D4, D5), when their state changes.
4. `docs/document-map.md`, in full (the Supervisor only): which document is in force for each subject, the settled decisions and the open conflicts.
5. A handover in `.ai/contexts/`, only if one is there (normally the map's "Now" block replaces it).
6. **[application_flow.md](application_flow.md), in full, before any work that plans or changes code, contracts, prompts or infrastructure.** Read it in sections until you have the whole file; reading only its headings or excerpts does not count. If it cannot be read, say so before going on. A session that only plans documents or answers questions about direction reads the sections it needs. (Settled 2026-12-18, map section 3.)

After the startup reading, do only what the user asks for now. Do not treat a request to acknowledge future work as permission to investigate or act.

## What ModeLLM is

ModeLLM is a Streamlit application that turns related uploaded datasets and a natural-language question into a dimensional data model and a visual dashboard. It uses Strands agents through Amazon Bedrock, dbt for model construction and testing, DuckDB for data storage and analysis, and Plotly for visualisation. It runs at https://modellm.blaym.io on ECS Fargate behind a Cloudflare tunnel.

Each run follows this path:

`Uploaded datasets → raw DuckDB tables → source profiling → conceptual model → dbt build and validation → accepted analytical results → Plotly charts → dashboard`

| Component | Location | Responsibility and dependencies |
| --- | --- | --- |
| Interface | `app.py`, `src/ui/` | Collects uploads and questions, submits runs through `RunManager`, and displays persisted run records and chart artifacts. |
| Execution | `src/execution.py`, `src/worker.py` | Starts and supervises the workflow process. Uses `src/config.py` for settings and budgets, and `src/workspace.py` for run paths and inputs. |
| Workflow | `src/workflow.py` | Owns stage order, acceptance, bounded repairs, and failure propagation. |
| Agents | `src/agents.py`, `src/agent_runtime.py`, `src/core/prompt/` | Assembles stage context, instructions, tools, and output schemas. The runtime handles Strands/Bedrock calls, streaming, caching, and invocation limits. |
| Sources and models | `src/data.py`, `src/dbt.py`, `src/modelling_validation.py` | Loads and profiles sources, writes generated dbt projects, and checks built models against the accepted conceptual plan. Uses DuckDB through `src/database.py` and SQL restrictions in `src/sql_policy.py`. |
| Analysis | `src/analysis.py`, `src/tools/analysis_tools.py` | Gives Analysis read-only access to validated models; executes final proposals transactionally. |
| Plotting | `src/visualisation.py`, `src/tools/result_tools.py` | Selects representations from accepted results, validates the plotting plan, and renders through Plotly. |
| Run records | `src/run.py`, `src/workspace.py`, `src/storage.py` | Run state, persisted events and results, artifact paths and retention. |
| Infrastructure | `infra/`, `.github/workflows/`, `Dockerfile` | CloudFormation stacks, deploy script, smoke checks, CI. |
| Development harness | `harness/` | Analysis and Plotting against frozen post-dbt bundles, without the UI ([harness/README.md](harness/README.md)). |

### Sources of truth

- **Contracts:** `src/core/contracts.py` (Pydantic schemas shared by agent outputs and acceptance checks). A contract is defined there and nowhere else.
- **Prompts:** `src/core/prompt/`; `src/agents.py` decides the context and tools sent with them.
- **Stage order and repair limits:** `src/workflow.py`.
- **Persisted run structure:** `src/run.py` (read by the UI and the saved-run loader).
- **The application map:** [application_flow.md](application_flow.md) links contracts, prompts, Python signatures, validation, data flow and consumers. **It must be kept up to date:** update it in the same change whenever a change affects what it documents. If the map and the code disagree, say so and fix the map.
- **Not this product:** the parent `/home/yarg/git/CLAUDE.md` and the `blaym-*` repositories describe Blaym. `../blaym-notebook/docs/overlaps/` holds the owner's cross-project direction documents: read them as sources and never edit them from here.
- **Git:** the owner commits, pushes and deploys. Commits and pushes are denied in `.claude/settings.json`.

### Analysis and plotting boundary

Analysis owns business calculations, populations and result grain. Plotting chooses visual encodings from accepted results. SQL execution, schema validation and successful rendering show mechanical validity, not analytical correctness. The findings stage stays in the code but is disabled in `src/workflow.py`.

### Billed model calls

Ordinary tests use local stubs. Building or using offline tooling (the harness or the benchmark) does not authorise billed Bedrock calls. Before any live run, get the owner's explicit approval for a fixed plan (models, number of runs, cost cap), and keep within it. The harness rules are in [harness/README.md](harness/README.md), with its design in [harness/DESIGN.md](harness/DESIGN.md) and [harness/IMPLEMENTATION_SPEC.md](harness/IMPLEMENTATION_SPEC.md). Frozen fixtures and experimental outputs stay under `harness/`; original saved runs are never edited.

## Supervisor protocol

The main session is the **Supervisor**. It plans, writes specs, dispatches subagents, reads the diffs and keeps the documents. Implementation goes to `worker`; verification goes to `reviewer`. This project is small, so the Supervisor may make a mechanical change of a few lines itself, and says so in the task's done note.

### Agents (`.claude/agents/`)

| Agent | Model | Job |
| --- | --- | --- |
| `worker` | Sonnet | Implements one task of an approved spec within its target files |
| `reviewer` | Sonnet | Verifies a task or group: requirements tested, tests run, real defects fixed, `application_flow.md` updated |
| `mapper` | Sonnet | Read-only code map of an unfamiliar area before a spec is written |

One subagent at a time, with no nesting (enforced in `.claude/settings.json`). Dispatch, wait for the completion notice, then go on.

### Specs (`.ai/plans/`)

Specs are for code changes. Product discovery (slice P1) needs no spec: the Supervisor shows the run or an alternative as screenshots, the owner reacts, and each decision goes to the map's section 3.

1. Write a spec from `.ai/plans/template.md` before any code changes. Section 0 holds the owner's Gate 0 answers; no task is dispatched while Gate 0 is open.
2. Break work into small, sequential tasks. Each task names its target files, requirements, the tests it adds and its acceptance criteria.
3. Ground every task in real paths and symbols: check the premises against the code with a few targeted reads, or use `mapper` for a large or unfamiliar area.

### Task loop

1. **Dispatch** a fresh `worker` with the spec path, the task ID and the exact files and line ranges to read.
2. **Audit** the diff: changes stay within the target files, with no needless abstractions. Read the substance, not only the file list.
3. **Verify:** run `reviewer` for contract, prompt, workflow or infrastructure changes; for a small mechanical change, read the diff and run the affected tests. Record the route in the done note.
4. **Advance:** mark the task `[x]` in the spec with a one-line done note, then dispatch the next one.

Tests: `uv run --frozen --extra dev pytest <paths>` for the affected tests; the full suite once at the end of a spec. Harness tests are collected explicitly: `uv run --frozen --extra dev pytest harness/tests`. No retries in a loop: when a test fails, find the cause from the code and the output first.

### Closing a spec

- `application_flow.md` describes the change (if it touched what the map documents).
- Owner decisions made during the spec are in `docs/document-map.md` section 3, with date and source.
- The map's "Now" block and section 1 are true.
- The spec moves to `.ai/archive/<YYYY-MM-DD>-<slug>.md` the day it is completed. Links to the old path are fixed in the same step.

## Documentation rules

1. **Current state only.** A document in force says what is true now, with a one-line status. Earlier versions are dated copies in `docs/archive/` (`<YYYY-MM-DD>-<name>-before-<reason>.md`), made before a direction document is rewritten.
2. **`docs/slices.md` is the current work list:** goal, scope and "done when" for open slices; a done slice is one row.
3. **A settled decision lives once,** in the map's section 3 (or the one document a section 3 row names as its home), with its date and source.
4. **Each open item has one home:** a decision for the owner in the map's section 4; waiting work in `docs/backlog.md`; a spec's own gates in the spec.
5. **The map's "Now" block is the session-to-session state:** state, order of work, next step, what waits on the owner. Update it at the end of any session that changes one of them. Write a handover only when a session stops mid-task with more than "Now" can hold.
6. **Australian English** in all written output.

## Folder rules

Put every file in its named home. If something fits nowhere, ask the owner first.

| What | Where |
| --- | --- |
| The application map | `application_flow.md` (top level) |
| Direction documents in force, the document map, the work list, the backlog | `docs/` top level |
| Findings and investigation records (what a run or probe showed) | `docs/findings/` (the older ones stay at the top level and in `todo/`; map section 3) |
| Superseded documents, dated | `docs/archive/` |
| Specs being worked on, and `template.md` | `.ai/plans/` |
| Completed specs and briefs used only by them | `.ai/archive/` |
| Handovers, only when a session stops mid-task (see documentation rule 5) | `.ai/contexts/` |
| Offline investigations with reproduction scripts | `experiment_doc/` |
| Harness code, fixtures and experimental output | `harness/` |
| The benchmark (planned) | `bench/` (spec `.ai/plans/next-release.md`) |
| Claude Code settings and agent definitions | `.claude/` |
