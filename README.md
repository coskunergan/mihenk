# Mihenk

*Mihenk* (Turkish: touchstone, the stone used to test whether gold is real).

A harness for [OpenCode](https://opencode.ai) that tests the code a **local** LLM says is "done". The first target is embedded C: power-fail-safe storage on NOR flash.

> **Status: work in progress.** Roles and a first driver script are written; Mihenk has not been measured yet. Plan: [docs/PLAN.tr.md](docs/PLAN.tr.md) (Turkish), section 9.

## How it works

The loop is run by a script, not by an LLM manager. The script calls each role with `opencode run --agent <role>`, runs the tests itself, and decides from test results. It commits a change only if more tests pass, and reverts it if fewer pass. The roles do work; they do not make decisions.

| Role | File | Job |
|---|---|---|
| Tester | `agents/mihenk-tester.md` | Writes a test from the specification alone: a reference model, long random sequences, limits and fault injection. |
| Solver ×2 | `agents/mihenk-solver.md` | Two solvers write complete solutions independently. The script runs both against the tests and against each other; disagreements are bugs. |
| Worker | `agents/mihenk-worker.md` | Fixes one bug until a given command passes, then stops. |
| Breaker | `agents/mihenk-breaker.md` | Read-only on the source. Writes tests that prove a violation, reports early. |
| Architect | `agents/mihenk-architect.md` | Called only when a bug resists two fixes. Decides how the design must change. |

Every role starts with an empty context. Roles share files in `.mihenk/`: the verbatim task, solution notes, handoff notes and design changes.

## Usage

Needs OpenCode 2.x, Python 3 (standard library only) and git; `--sandbox` also needs bubblewrap. The script copies `agents/` into a private OpenCode home for each run, so your own configuration is not touched.

```bash
python3 mihenk.py run benchmark/kvstore --minutes 240 --sandbox
```

The project directory holds the task, the interface files and a `mihenk.json`:

```json
{
  "task": "GOREV.md",
  "editable": ["kv.c"],
  "basic_test": "make test",
  "test_template": "cc -std=c11 -Wall -Wextra -O2 kv.c flash_sim.c {file} -o {bin} && ./{bin}",
  "model": "masaustu/qwen4#low"
}
```

Each run writes to `~/mihenk-runs/<time>/`: `log.txt`, `events.jsonl`, every role's output in `reports/`, the final code in `work/` (a git repository with one commit per accepted fix) and the two solutions in `sol_a/` and `sol_b/`. With `--score-cmd` an external scorer, for example a hidden test, runs outside the sandbox after every accepted change.

With `--sandbox`, each role sees only its own working directory. The two solvers cannot see each other.

## Benchmark

`benchmark/kvstore/` contains a power-fail-safe key-value store on simulated NOR flash (4 × 2048-byte sectors, 2 KB RAM, transactions, wear levelling, power cuts at any write or erase). The task text (`GOREV.md`) is in Turkish. The hidden test (38 checks) is intentionally not published, so that it stays useful.

Results so far. One run each, Qwen4-35B-A3B at 4 bit, local, single prompt, isolated sandbox:

| Setup | Hidden checks passed | Time |
|---|---|---|
| Single agent, effort low | 31 / 38 | 11 min |
| Single agent, effort default | 34 / 38 | 62 min |
| GVS v1 (paper-style scaffold) | 28 / 38 | 89 min |
| GVS v2 (previous agents), effort low | 20 / 38 (stopped) | 306 min |

So far the multi-agent runs score **below** the single agent. Mihenk's planned changes are a response to that (see the plan).

## Credits

The core idea comes from the GVS5H paper ([arXiv:2608.26480](https://arxiv.org/abs/2608.26480), [code](https://github.com/slee-persis/GVS5H)). Other ideas and lessons come from [Anthropic](https://anthropic.com/engineering/effective-harnesses-for-long-running-agents), [OpenAI](https://developers.openai.com/blog/run-long-horizon-tasks-with-codex), [Cognition](https://cognition.ai/blog/dont-build-multi-agents), [Hermes Agent](https://github.com/NousResearch/hermes-agent) and [obra/superpowers](https://github.com/obra/superpowers). The full list is in the plan.
