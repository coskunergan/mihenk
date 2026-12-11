# Mihenk

*Mihenk* (Turkish: touchstone, the stone used to test whether gold is real).

A multi-agent harness for [OpenCode](https://opencode.ai) that tests the code a **local** LLM says is "done". Independent testers, two architects, breakers and a judge check it before it is accepted. The first target is embedded C: power-fail-safe storage on NOR flash.

> **Status: work in progress.** The role files in `agents/` are the second iteration (GVS v2). The changes planned for Mihenk ([docs/PLAN.tr.md](docs/PLAN.tr.md), Turkish) are not applied yet, and Mihenk itself has not been measured.

## How it works

| Role | File | Job |
|---|---|---|
| Manager | `agents/mihenk.md` | Runs the loop. It writes no code. |
| Tester | `agents/mihenk-tester.md` | Writes an independent test from the specification alone, before any code exists. |
| Architect ×2 | `agents/mihenk-architect.md` | Two architects write independent drafts without seeing each other. A third compares them and merges. |
| Worker | `agents/mihenk-worker.md` | Implements the design and fixes failing tests. |
| Breaker | `agents/mihenk-breaker.md` | Attacks the code in two stages: specification compliance first, then a free attack. |
| Judge | `agents/mihenk-judge.md` | Decides DONE or CONTINUE. Nobody else can declare the task finished. |

Every agent starts with an empty context. Agents communicate only through files in `.mihenk/`: the verbatim task, a rule contract, the drafts, the design, notes tagged `[EVIDENCE]` or `[ASSUMPTION]`, and a bug list.

## Install (OpenCode 2.x)

```bash
cp agents/*.md ~/.config/opencode/agents/
opencode run --agent mihenk "Do the task in GOREV.md completely. Verification command: make test"
```

## Benchmark

`benchmark/kvstore/` contains a power-fail-safe key-value store on simulated NOR flash (4 × 2048-byte sectors, 2 KB RAM, transactions, wear levelling, power cuts at any write or erase). The task text (`GOREV.md`) is in Turkish. The hidden test (38 checks) is intentionally not published, so that it stays useful.

Results so far. One run each, Qwen4-35B-A3B at 4 bit, local, single prompt, isolated sandbox:

| Setup | Hidden checks passed | Time |
|---|---|---|
| Single agent, effort low | 31 / 38 | 11 min |
| Single agent, effort default | 34 / 38 | 62 min |
| GVS v1 (paper-style scaffold) | 28 / 38 | 89 min |
| GVS v2 (these agents), effort low | 20 / 38 (run still in progress) | 250+ min |

So far the multi-agent runs score **below** the single agent. Mihenk's planned changes are a response to that (see the plan).

## Credits

The core idea comes from the GVS5H paper ([arXiv:2608.26480](https://arxiv.org/abs/2608.26480), [code](https://github.com/slee-persis/GVS5H)). Other ideas and lessons come from [Anthropic](https://anthropic.com/engineering/effective-harnesses-for-long-running-agents), [OpenAI](https://developers.openai.com/blog/run-long-horizon-tasks-with-codex), [Cognition](https://cognition.ai/blog/dont-build-multi-agents), [Hermes Agent](https://github.com/NousResearch/hermes-agent) and [obra/superpowers](https://github.com/obra/superpowers). The full list is in the plan.
