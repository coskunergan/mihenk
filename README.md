# Mihenk

*Mihenk* (Turkish: touchstone, the stone used to test whether gold is real).

A harness that tests the code a **local** LLM says is "done". A Python script runs the loop; each role runs as an [OpenCode](https://opencode.ai) agent on a local model. The first target is embedded C: power-fail-safe storage on NOR flash.

> **Status: work in progress.** Each role is being tested on small tasks with known answers before full runs; Mihenk has not been measured end to end yet. Plan: [docs/PLAN.tr.md](docs/PLAN.tr.md) (Turkish), section 9.

## How it works

Three layers:

| Layer | What | Job |
|---|---|---|
| Control | `mihenk.py` (Python, standard library) | Picks the profile through the planner, calls the roles in order or in parallel, runs the tests, commits or reverts, applies the thinking budgets. All decisions are made here. |
| Agent runtime | OpenCode, `opencode run --agent mihenk-<role>` | Runs one role in a fresh session with its tools (read, edit, shell) and permissions. OpenCode's own subagents and manager agents are not used. |
| Model | a local model behind an OpenAI-compatible server (here Qwen4-35B-A3B on Radiance via llama-swap) | Thinks and writes. Roles that run one at a time use the full-context model (`model`, 256K); roles that run at the same time use a parallel server (`model_parallel`, 2 requests x 192K). |

The loop is run by the script, not by an LLM manager. It commits a change only if more tests pass, and reverts it if fewer pass. The roles do work; they do not make decisions. Only one function of the script starts the agent runtime, so another runtime could replace OpenCode; the role files would have to be adapted.

**Flow.** The whole run (profile `heavy`, new code). Boxes are roles (OpenCode agents); diamonds are decisions the script makes from test results.

```mermaid
flowchart TD
    T([TASK.md + interface files]) --> P[Planner: pick a profile]
    P -->|review| RV[Two reviewers in parallel, then merger] --> ANS([answer.md])
    P -->|single| CO[One coder does the whole task] --> REP
    P -->|heavy / medium / light| PAR

    subgraph PAR [In parallel, 2 slots, each role in its own copy]
        TE[Tester: test + harness + reference model + coverage map]
        MO[Modeler: independent second model from the specification]
        SA[Solver a]
        SB[Solver b]
    end

    TE --> G1{Test passes on the tester's own model?}
    G1 -->|no, up to 2 fixes| TE
    G1 -->|still no| STOP([Run stops: the test cannot be trusted])
    G1 -->|yes| HIDE[Model hidden from all solvers]
    HIDE --> X{Cross-check: test against the independent model}
    MO --> X
    X -->|rule fails there| J1[Two referees, each in a copy without the solution]
    J1 -->|both: test right| KEEP[Check stays in the gate]
    J1 -->|both: test wrong| TF[Tester fixes the check, re-proven on its model]
    J1 -->|split| DIS[Check excluded from the gate]
    X -->|no difference| SH
    KEEP --> SH
    TF --> SH
    DIS --> SH

    SA --> SH{Checks both solutions fail?}
    SB --> SH
    SH -->|yes| J2[Two referees] --> RANK
    SH -->|no| RANK[Keep the solution with the fewest failing rules, then checks]
    RANK --> DI[Distinguisher: probe whose output differs between a and b]
    DI --> AR[Arbiter, in a copy without the solution: which output is required?]
    AR -->|kept solution wrong| BUGS[(Open bugs)]
    AR -->|kept solution right| LOOP

    subgraph LOOP [Loop, one job at a time, 256K]
        S{Any failing check or open bug?}
        S -->|yes| W[Worker fixes one bug]
        W --> A{Fewer failing checks and no rule that passed now fails?}
        A -->|yes| C[Commit]
        A -->|no| R[Revert, raise the thinking level]
        R -->|2 failed attempts| ARC[Architect: design change] --> W
        R -->|4 attempts without progress| GIVE[Give up on this bug]
        C --> S
        GIVE --> S
        S -->|no| BR[Breaker: new test for a missed violation]
        BR --> V{Fails? Two referees: is the test right?}
        V -->|right| S
        V -->|wrong| RM[Breaker test removed] --> S
        V -->|nothing found twice in a row| GC[Goal checker: does the change do what the task asked?]
        GC -->|missing| S
    end
    BUGS --> S
    GC -->|done| REP[Reporter: report.md in the task's language]
    REP --> FIN([report.md])
```

What makes a decision trustworthy here:
- **Only test results decide.** A change is committed only if failing checks go down and no rule that passed before now fails. Roles never decide by saying so.
- **The test is checked three ways before it decides anything:** against the tester's own model, against an independent model, and on the checks both solutions fail. Every referee decision takes two referees; a split excludes the check.
- **Roles that judge the specification never see the solution:** referees and the arbiter work in copies without it. Workers and breakers cannot change tests, harness or interface files; such changes are undone.
- **A bug without a test** (from the distinguisher or the goal checker) is closed only when its finder no longer sees it.
- **Limits:** at most 40 worker calls, per-role timeouts, `--minutes` for the whole run (0 means no limit).

**Profiles.** A planner reads the task and picks a profile (`--profile` overrides it):

| Profile | For | Roles |
|---|---|---|
| `heavy` | a new module or large change with easy-to-miss rules (faults, persistence, resource limits) | tester, two solvers, distinguisher, worker, breaker, architect |
| `medium` | a feature or bug fix within the existing design | tester, worker, one breaker round |
| `light` | a small mechanical change | tester, worker |
| `review` | explain or analyse code; nothing is changed | two reviewers, merger |
| `single` | baseline: the plain single agent in the same harness, to measure what the harness adds | one solver |

**Thinking budgets.** A small proxy between OpenCode and the model server adds a thinking budget (`reasoning.max_tokens`) to every request and counts the tokens each role uses. Levels are 2k, 4k, 8k, 16k and 32k tokens. A short assessor call rates each new job; a job that fails is retried one level higher. On one hard design question, an unbounded answer took 145 s and a 1000-token budget 14 s. The parallel server (2 x 192K, the same cache as 3 x 128K) keeps single-request speed and gives about 1.7-1.8x the total throughput with two requests.

| Role | File | Job |
|---|---|---|
| Planner | `agents/mihenk-planner.md` | Picks the profile. |
| Assessor | `agents/mihenk-assessor.md` | Rates how much thinking a job needs (level 0-4). |
| Tester | `agents/mihenk-tester.md` | Writes a test from the specification alone: a reference model, long random sequences, limits and fault injection. Proves the test on its own model before it is used. |
| Modeler | `agents/mihenk-modeler.md` | Writes a second reference model from the specification alone, without seeing the tester's files. Used to cross-check the tester's test. |
| Referee | `agents/mihenk-referee.md` | Decides whether a failing check follows the specification, before anyone changes the code to satisfy it. |
| Solver | `agents/mihenk-solver.md` | Writes one complete solution; two solvers work independently. |
| Distinguisher | `agents/mihenk-distinguisher.md` | Writes a probe whose output differs between the two solutions (after S*). |
| Arbiter | `agents/mihenk-arbiter.md` | Decides which of two outputs the specification requires. |
| Worker | `agents/mihenk-worker.md` | Fixes one bug until a given command passes, then stops. |
| Breaker | `agents/mihenk-breaker.md` | Read-only on the source. Writes tests that prove a violation, reports early. |
| Architect | `agents/mihenk-architect.md` | Called only when a bug resists two fixes. Decides how the design must change. |
| Goal checker | `agents/mihenk-checker.md` | After the tests pass, checks that the change does what the task asked. |
| Reporter | `agents/mihenk-reporter.md` | Writes the final report from the run's facts, in the task's language. |
| Coder | `agents/mihenk-coder.md` | Profile `single` only: the plain single agent, for comparison. |
| Reviewer, merger | `agents/mihenk-reviewer.md`, `agents/mihenk-merger.md` | Profile `review`: two independent answers, disagreements checked in the code. |

**Language.** Every working role thinks and writes in English, where the model is strongest. Only the user-facing results (the final report and the answer of a review) are written in the language of the task, so a Turkish task gets a Turkish report and an English task an English one.

Every role starts with an empty context. Roles share files in `.mihenk/`. The tester's and the solvers' results are cached by a hash of everything they depend on (`--no-cache` forces a fresh run).

## Usage

Needs OpenCode 2.x, Python 3 (standard library only) and git; `--sandbox` also needs bubblewrap. The script copies `agents/` into a private OpenCode home for each run, so your own configuration is not touched.

```bash
python3 mihenk.py run benchmark/kvstore --minutes 120 --sandbox            # the planner picks a profile
python3 mihenk.py run myproject --profile review --question "How does X work?"
```

The project directory holds the task, the interface files and a `mihenk.json`:

```json
{
  "task": "TASK.md",
  "editable": ["kv.c"],
  "basic_test": "make test",
  "test_template": "cc -std=c11 -Wall -Wextra -O2 kv.c flash_sim.c {file} -o {bin} && ./{bin}",
  "model": "masaustu/qwen4#low",
  "model_parallel": "masaustu/qwen4-par#low"
}
```

Each run writes to `~/mihenk-runs/<time>/`: `log.txt`, `events.jsonl`, every role's output in `reports/`, the final code in `work/` (a git repository with one commit per accepted fix) and the two solutions in `sol_a/` and `sol_b/`. With `--score-cmd` an external scorer, for example a hidden test, runs outside the sandbox after every accepted change.

With `--sandbox`, each role sees only its own working directory. The two solvers cannot see each other.

The tester's model and the modeler's model are swapped in for the editable source by renaming it in `test_template`. If the test command does not name the source (for example `make test`), set `"model_template"` with `{file}`, `{bin}` and `{model}`; the run stops with a clear message otherwise.

Known limits of the isolation:
- Referees and the arbiter work in copies that do not hold the solution source. The tester works in the project; for new code the source is still a stub, for a change to existing code it must build against the real code. A `read: deny` rule alone does not stop a role with a shell from reading a file.
- The sandbox keeps the network: the roles reach the model server through it. OpenCode's web search is denied, but a shell command could still reach the network.

## Tests of the driver

`tests/test_driver.py` checks the driver's decisions with fake roles, in under a second, without a model or a compiler: a crash counts as all checks failing, a gate in a parallel job stops the run, a tester's test must pass on its own model, the solution with fewer failing checks is kept, a fix that crashes the code is undone, scratch files stay out of commits, and a run without a time limit still ends. Since the code review of 2026-12-12 also: excluded rules do not count, a worker cannot change tests or other project files, partial progress does not count toward giving up, a bug without a test needs its probe to change, referees work in separate copies without the solution, the last verdict line counts, a hanging breaker test does not stop the run, and the budget proxy passes chunked bodies and path prefixes.

```bash
python3 -m unittest discover -s tests -v
```

## Benchmark

`benchmark/kvstore/` contains a power-fail-safe key-value store on simulated NOR flash (4 × 2048-byte sectors, 2 KB RAM, transactions, wear levelling, power cuts at any write or erase). The task text (`TASK.md`) is in Turkish. The hidden test (38 checks) is intentionally not published, so that it stays useful.

Results so far. One run each, Qwen4-35B-A3B at 4 bit, local, single prompt, isolated sandbox:

| Setup | Hidden checks passed | Time |
|---|---|---|
| Single agent, effort low | 31 / 38 | 11 min |
| Single agent, effort default | 34 / 38 | 62 min |
| GVS v1 (paper-style scaffold) | 28 / 38 | 89 min |
| GVS v2 (previous agents), effort low | 20 / 38 (stopped) | 306 min |
| Mihenk, profile single (the plain coder alone, same thinking budgets, 256K) | 27 / 38 | 17 min |
| Mihenk, profile heavy (thinking budgets, parallel tester and solvers, 128K, level 4) | 35 / 38 | 120 min (time limit) |
| **Mihenk, profile heavy** (256K for roles that run alone, level capped at 3, no time limit) | **35 / 38** | **73 min**, finished on its own |

Small end-to-end tests of the current Mihenk (known answers, Qwen4 4-bit with thinking budgets):

| Test | Profile | Result | Time |
|---|---|---|---|
| fix a planted bug in `kv_del` (hidden test 31/38 before) | medium (chosen by the planner) | hidden test 38/38 | 10 min, of which the tester 9 |
| explain how `kv_commit` survives a power cut | review | correct, cited answer in Turkish; the merger corrected errors of both reviewers | 20 min |
| tell the reference solution from a GC bug the tester's test missed | distinguisher + arbiter | found the difference, arbiter chose the reference | 8 min |

The heavy run went 23 → 26 → 32 → 35 over its fix rounds; the breaker then found one more real violation that was still open at the time limit. It is a single run and took about twice as long as the best single-agent run, so it shows the method can add points, not by how much on average. Under the same thinking budgets the plain coder alone (profile single) reached 27/38 in 17 minutes; it missed every power-cut test, which its own tests did not try. So the heavy profile added 8 points over the baseline, at about seven times the time.

The earlier multi-agent runs (GVS v1, v2) scored **below** the single agent. Mihenk's planned changes are a response to that (see the plan).

## Credits

The core idea comes from the GVS5H paper ([arXiv:2608.26480](https://arxiv.org/abs/2608.26480), [code](https://github.com/slee-persis/GVS5H)). Other ideas and lessons come from [Anthropic](https://anthropic.com/engineering/effective-harnesses-for-long-running-agents), [OpenAI](https://developers.openai.com/blog/run-long-horizon-tasks-with-codex), [Cognition](https://cognition.ai/blog/dont-build-multi-agents), [Hermes Agent](https://github.com/NousResearch/hermes-agent) and [obra/superpowers](https://github.com/obra/superpowers); the distinguisher follows S* ([arXiv:2502.14382](https://arxiv.org/abs/2502.14382)) and the independent tester AgentCoder ([arXiv:2312.13010](https://arxiv.org/abs/2312.13010)). The full list is in the plan.
