<div align="center">

<img src="assets/watcher-logo.svg" alt="Watcher Agent Logo" width="88" height="88" />

# Watcher Agent

**Don't trust AI code. Verify it.**

*An independent AI coding orchestration & verification gate combining **Antigravity CLI** (planning & evidence review), **OpenCode CLI** (subordinate execution), and **Watcher** (authoritative diff, safety, and test verification).*

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-38BDF8?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-34D399?style=for-the-badge)](LICENSE)
[![CLI: watcher](https://img.shields.io/badge/CLI-watcher%20v0.2.0-0EA5E9?style=for-the-badge)](#usage)
[![Tests: 94 Passing](https://img.shields.io/badge/tests-94%20passing-22C55E?style=for-the-badge)](#development)

[Launch Video](#-launch-video) · [Why It Matters](#-why-it-matters) · [Architecture](#-how-it-works) · [Installation](#-installation) · [Usage](#-usage) · [Safety](#-safety-guarantees) · [License](#-license)

</div>

---

## 🎬 Launch Video

> **Click the poster below** to watch the 30-second product launch film (`1920×1080`, H.264) included directly in this repository:

<div align="center">

[![Watcher Agent — Don't Just Generate. Verify.](assets/watcher-poster.jpg)](assets/watcher-demo.mp4)

**[▶ Watch `assets/watcher-demo.mp4`](assets/watcher-demo.mp4)**

</div>

---

## 🧠 What Watcher Agent Does

Watcher Agent orchestrates **two real AI CLIs** behind an **independent verification gate** so no single agent plans, edits, and grades its own work:

| Role | Tool | Responsibility |
|---|---|---|
| **Reasoning & Review** | **Antigravity CLI** (`agy`) | Runs in read-only `--mode plan` to analyze repository context, generate structured JSON plans, review real git diffs + test outputs, and issue targeted correction instructions. |
| **Coding Executor** | **OpenCode CLI** (`opencode`) | Acts strictly as the subordinate coding executor inside the target workspace using `--format json --auto`. |
| **Independent Gate** | **Watcher** (`watcher`) | Never trusts agent claims. Captures `HEAD` baseline diffs, detects mocks/stubs/placeholders, runs allowlisted tests without `shell=True`, enforces audit mutation guards, and rejects unverified work. |

> **Command isolation:** Watcher installs only the `watcher` command. It **never** installs an `agy` console shim so the real Antigravity CLI (`agy`) is never shadowed.

---

## 🎯 Why It Matters

**Generated code ≠ verified code.** Coding agents frequently exit with code `0` and report success while leaving behind subtle failure modes:

- **Silent mocks & stubs:** Returning hardcoded dictionaries, `MagicMock()`, `TODO`, or `NotImplementedError` instead of real implementations.
- **Test-only or docs-only shortcuts:** Modifying only test assertions or markdown files on a feature/bugfix task.
- **Unverified blind spots:** Mutating source code inside repositories that have no test suite configured or detected.
- **Accidental production edits during audits:** Asking an agent to audit a repository and discovering it rewrote controllers, schemas, or `package.json`.
- **Unsafe shell execution:** Running arbitrary chained shell strings or leaking tokens into logs.

Watcher Agent enforces **evidence over assumptions**: if Watcher cannot prove the change against real git diffs, anti-mock checks, and passing tests, the run ends in `FAIL`, `BLOCKED`, or `NOT VERIFIED` — never a false success.

---

## ⚙ How It Works

### Architecture Flowchart

```mermaid
flowchart TD
    A[User Task] --> B[Preflight]

    B --> H[Classify Task Mode]

    H --> C{Audit Task?}
    C -- Yes --> G[Capture Baseline]
    C -- No --> D{Test command available?}
    D -- No --> E[Auto-detect]
    E -- No --> F[BLOCKED - No mutation]
    E -- Yes --> G
    D -- Yes --> G

    G --> I[Antigravity Plan]
    I --> J[OpenCode Execute]

    J --> K[Watcher Independent Verification]
    K --> L{Safety + Tests + Evidence PASS?}

    L -- No --> M[Antigravity Reviews Real Evidence]
    M --> N{Cycles Left?}
    N -- Yes --> O[Targeted Fix Instruction]
    O --> J
    N -- No --> P[NOT VERIFIED]

    L -- Yes --> Q[Antigravity Final Review]
    Q --> R{Approved?}

    R -- No --> M
    R -- Yes --> S[COMPLETE]
```

### Explicit State Machine

Every orchestration run progresses through logged lifecycle transitions recorded in `result.transitions` (with `from`, `to`, `reason`, and `timestamp`):

```text
PREFLIGHT
    ↓
CLASSIFIED
    ↓
BASELINE_CAPTURED
    ↓
PLANNED
    ↓
EXECUTING
    ↓
VERIFYING
    ↓
REVIEWING
    ├── COMPLETE       (Watcher PASS + Antigravity approval)
    ├── CORRECTING     → EXECUTING (bounded by --max-cycles)
    ├── BLOCKED        (missing CLI, missing test suite for code tasks, or API failure)
    └── NOT_VERIFIED   (non-git target, missing backend evidence, or max cycles exhausted)
```

### Task Classification & Hard Mutation Guard

Task classification runs **before** test-command enforcement:

- **Code Tasks (`FEATURE`, `BUGFIX`, `REFACTOR`, `TEST`):**
  - Acceptance tests are **mandatory**. If no test command is configured or auto-detected, Watcher halts immediately in `BLOCKED` before any file mutation occurs.
  - Mock-only, placeholder-only, test-only, frontend-only (on backend tasks), and doc-only diffs are rejected.
- **Audit & Report Tasks (`AUDIT_DOCS`):**
  - Tests are **optional**, allowing repositories without test suites to be audited safely.
  - Substantive documentation/report deliverables are required.
  - **Hard Mutation Guard:** Modifying production code (`.py`, `.ts`, `.js`, etc.) or dependency manifests (`package.json`, `pyproject.toml`, etc.) is strictly blocked by default. Pass `--allow-code-fixes` only when fixes during an audit are explicitly intended.

---

## 📦 Installation

### Prerequisites

- **Python 3.11+**
- **Git** (required inside target repositories for baseline diff verification)
- **Antigravity CLI** (`agy` / `agy.exe`) installed and authenticated
- **OpenCode CLI** (`npm install -g @opencode/cli`) installed and configured with an active provider

### Install Watcher Agent

```bash
git clone https://github.com/ChiragSharma-DEV/Watcher-Agent.git
cd Watcher-Agent
pip install -e .
```

Verify your environment from any project directory:

```bash
watcher doctor
```

Expected healthy output:

```text
Antigravity CLI: FOUND at ...\agy.exe
OpenCode CLI:    FOUND at ...\opencode.exe
Overall:         READY
```

> **Upgrading from an older shim setup:** If an older package left a stale `agy.exe` / `agy-script.py` inside your Python `Scripts` folder, remove only that stale shim so it never shadows the real Antigravity binary.

---

## 🚀 Usage

By default, Watcher targets the **current working directory** (or pass `--dir <path>`).

### Quick Start

```bash
cd /path/to/your-project

# 1. Check CLI availability, git status, and detected test command
watcher doctor

# 2. Generate a structured implementation plan with Antigravity (no edits)
watcher plan "Add real authentication with backend validation"

# 3. Execute the full Antigravity -> OpenCode -> Watcher verification loop
watcher run "Add real authentication with backend validation" --max-cycles 3

# 4. Run independent verification standalone
watcher verify
```

### Common Workflows

**Specify target directory, test command, and build command:**

```bash
watcher run "Implement JSON persistence in src/ledger.py" \
  --dir /path/to/project \
  --test-command "python -m pytest -q" \
  --max-cycles 3

watcher verify --dir /path/to/project --test-command "npm test" --build
```

**Run a read-only security or code audit (Hard Mutation Guard active):**

```bash
watcher run "Audit this repository for security risks and write findings to SECURITY_AUDIT.md" \
  --dir /path/to/project
```

**Permit code fixes during an audit task:**

```bash
watcher run "Audit and fix input validation issues and document them in AUDIT.md" \
  --dir /path/to/project \
  --allow-code-fixes
```

**Select separate models per CLI, preview safely, or emit JSON:**

```bash
# Separate models for OpenCode vs. Antigravity
watcher run "Fix parser edge case" --opencode-model opencode/deepseek-v4.1-flash-free

# Dry run (no CLIs executed, no files modified)
watcher run "Implement feature" --dir /path/to/project --dry-run

# Machine-readable JSON output (logs on stderr, JSON on stdout)
watcher run "Implement feature" --json > result.json
watcher verify --json > verification.json
```

### CLI Reference

| Command | Purpose |
|---|---|
| `watcher doctor` | Validate real `agy` & `opencode` executables, git repo, test detection, and stale shim checks. |
| `watcher plan "<task>"` | Request a structured JSON plan from Antigravity without executing edits. |
| `watcher run "<task>"` | Run the full state-machine orchestration and bounded correction loop. |
| `watcher verify` | Independently run baseline/git diff analysis, anti-mock checks, tests, and build verification. |

| Flag | Applies To | Description |
|---|---|---|
| `--dir PATH` | all | Target project directory (defaults to current working directory). |
| `--max-cycles N` | `run`, `plan` | Maximum correction cycles (`1`–`20`, default `3`). |
| `--test-command CMD` | `run`, `plan`, `verify` | Acceptance test command (must be allowlisted, no shell operators). |
| `--build-command CMD` | `run`, `plan`, `verify` | Optional build verification command. |
| `--opencode-command PATH` | all | Explicit path to the `opencode` executable. |
| `--antigravity-command PATH` | all | Explicit path to the real `agy` executable. |
| `--model MODEL` | `run`, `plan` | Model passed to both CLIs. |
| `--opencode-model MODEL` | `run`, `plan` | Model override passed specifically to OpenCode CLI. |
| `--antigravity-model MODEL` | `run`, `plan` | Model override passed specifically to Antigravity CLI. |
| `--allow-docs-only` | `run`, `verify` | Accept substantive documentation-only deliverables (`AUDIT_DOCS`). |
| `--allow-code-fixes` | `run`, `verify` | Permit source/dependency edits during an `AUDIT_DOCS` task. |
| `--baseline REV` | `verify` | Git revision to diff against (defaults to `HEAD`). |
| `--require-backend` | `verify` | Enforce backend/persistence evidence even without task text. |
| `--task "text"` | `verify` | Original task prompt used for backend-signal & audit detection. |
| `--build` | `verify` | Auto-detect and run a build command. |
| `--standalone` | `run` | Run OpenCode with an isolated private server rooted in `--dir` (default: enabled). |
| `--no-standalone` | `run` | Connect OpenCode to the shared background service instead of a private server. |
| `--dry-run` | `run`, `plan`, `verify` | Preview commands and environment without modifying files. |
| `--json` | all | Emit structured JSON output to stdout. |
| `--offline-planner` | `run`, `plan` | Legacy heuristic planner for offline/unit testing (not real `agy`). |

**Exit codes:** `0` = `PASS` / `COMPLETE` (or successful dry run), `1` = verification failed or `BLOCKED`, `2` = invalid/unsafe configuration.

---

## 🛡 Safety Guarantees

- **No `shell=True`:** Every test, build, git, and CLI subprocess uses explicit Python argument lists.
- **Allowlist & metacharacter rejection:** Shell operators (`&&`, `||`, `;`, `|`, `>`, `<`, backticks, `$(...)`) are rejected; only allowlisted runners (`python`, `pytest`, `npm`, `node`, `go`, `cargo`, `dotnet`, `mvn`, `gradle`, etc.) are permitted.
- **Destructive operation guard:** Blocks dangerous invocations such as `rm -rf`, `del /f`, `format`, `git reset --hard`, `git clean -fdx`, and `git push --force`.
- **Windows shim translation:** Maps Node package manager `.cmd`/`.ps1` shims (`npm`, `npx`, `yarn`, `pnpm`) directly to `node <cli.js>` without invoking a shell.
- **Secret redaction & isolated artifacts:** Redacts tokens, Bearer credentials, private keys, and connection strings before writing logs or JSON evidence under `%TEMP%\watcher-agent\<id>\`.
- **Target-directory & `.opencode` containment:** Runs OpenCode in `--standalone` mode rooted at the caller's `--dir` / current working directory by default, scopes diffs via `git diff --relative`, and blocks writes inside `.opencode/` or outside the target project directory.
- **Authoritative Watcher gate:** Antigravity cannot approve an implementation if Watcher verification fails or returns `NOT VERIFIED`.

---

## ⚠ Known Limitations

- Real `agy` and `opencode` CLIs are required for `watcher run` and `watcher plan`; missing/unauthenticated CLIs result in `BLOCKED`.
- Target projects must be Git repositories for diff-based verification (`NOT VERIFIED` otherwise).
- Pre-existing dirty working-tree edits before run start appear in the baseline `HEAD` diff; start from a clean tree for isolated diffs.
- Chained shell test commands (`cmd1 && cmd2`) are intentionally blocked; wrap multi-step test commands in a script invoked via an allowlisted runtime.
- Passing a single `--model` flag to both CLIs may fail if Antigravity and OpenCode expect different model IDs; use `--opencode-model` and `--antigravity-model` separately.

---

## 🧪 Development

Run the test suite:

```bash
python -m pytest tests -q
```

All end-to-end integration tests using real `agy` and `opencode` CLIs should target disposable Git repositories outside this source tree.

---

## 📄 License

This project is licensed under the **[MIT License](LICENSE)**.

<details>
<summary>Launch Video Media Attributions</summary>

- Background music in `assets/watcher-demo.mp4`: *Happy Beats / Business Moves Vol. 12* by [ende.app](https://ende.app) (CC BY 4.0).
- UI & impact sound effects in `assets/watcher-demo.mp4`: [Kenney.nl](https://kenney.nl) (CC0 1.0 Public Domain).

</details>
