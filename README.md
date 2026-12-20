# Mihenk

*Mihenk* (Turkish: touchstone, the stone used to test whether gold is real). Version 5.0.2 (`MIHENK_VERSION` in `mihenk.py`, `python3 mihenk.py --version`).

A harness that tests the code a **local** LLM says is "done". A Python script runs the loop; each role runs as an [OpenCode](https://opencode.ai) agent against an OpenAI-compatible model server (local GPU or Google Colab). The first target is embedded C: power-fail-safe storage on NOR flash. The role files are language-neutral; other languages (C++, Rust) are set up through `mihenk.json`.

## How it works

Three layers:

| Layer | What | Job |
|---|---|---|
| Control | `mihenk.py` (Python, standard library) | Picks the profile through the planner, calls the roles in order or in parallel, runs the tests, commits or reverts, applies the thinking budgets. All decisions are made here. |
| Agent runtime | OpenCode, `opencode run --agent mihenk-<role>` | Runs one role in a fresh session with its tools (read, edit, shell) and permissions. OpenCode's own subagents and manager agents are not used. |
| Model | OpenAI-compatible server on a local GPU or Google Colab (tested with `Qwen4-35B-A3B` and `Inkling 2 Mini` on Basalt) | Thinks and writes. |

The loop is run by the script, not by an LLM manager. It commits a change only if more tests pass, and reverts it if fewer pass. The roles do work; they do not make decisions.

What makes a decision trustworthy here:
- **Only test results decide.** A change is committed only if failing checks go down and no rule that passed before now fails. Roles never decide by saying so.
- **The test is checked before it decides anything:** it must pass on the tester's own model, then the independent implementations (the modeler's model and the solutions) vote on it. A check most of them fail is turned into one short concrete scenario by the distinguisher, and the arbiter decides which output the specification requires. A wrong check goes back to the tester; an undecided one is excluded.
- **Roles that judge the specification never see the solution:** referees and the arbiter work in copies without it. Workers and breakers cannot change tests, harness or interface files; such changes are undone.
- **A bug without a test** (from the distinguisher or the goal checker) is closed only when its finder no longer sees it.
- **A defective check can be challenged:** a worker or the architect can report `TEST DEFECT: file:line — why` with the values it observed. Two referees then judge the check again, once. If both agree, the tester repairs it; a repair that loses checks or disables fault helpers is undone and the check leaves the gate.
- **Limits:** at most 40 worker calls, per-role timeouts, `--minutes` for the whole run (0 means no limit).

**Profiles.** A planner reads the task and picks a profile automatically (`--profile` overrides it). Every profile except `single` requires **two models** (auto-discovered from the model server or OpenCode config if `second_model` is not set in `mihenk.json`):

| Profile | Models | Solvers | Testers | Breaker rounds | Architect | Thinking level | For & Roles |
|---|---:|---:|---:|---:|---|---|---|
| `heavy` | 2 | 2 | 2 | 6 (alternating) | Yes | High (`+1`) | New modules or complex changes with strict rules (faults, persistence, limits). Reader, two testers, two solvers, cross-break, blind jury, distinguisher, worker, breaker, architect; two-model arbiters, referees, and goal-check. |
| `medium` | 2 | 1 | 1 | 1 | No | Normal (`0`) | Features or bug fixes within an existing design. Tester, worker, one breaker round, two-model referees and arbiters. |
| `light` | 2 | 1 | 1 | 0 | No | Low (`-1`) | Small, mechanical changes with clear scope. Tester, worker, two-model referees. |
| `review` | 2 | 0 | 0 | 0 | No | Normal (`0`) | Read-only code analysis or questions (nothing is modified). Two independent reviewers (one per model) and a merger. |
| `single` | 1 | 1 | 0 | 0 | No | Normal (`0`) | Baseline comparison on one model (no tester, referee, breaker, or architect) to measure what Mihenk adds. |

**Thinking budgets.** A small HTTP/HTTPS proxy between OpenCode and the model server adds a thinking budget (`reasoning.max_tokens`) to every request and counts the tokens each role uses. Levels are 2k, 4k, 8k, 16k and 32k tokens. A short assessor call rates each new job; a job that fails is retried one level higher.

| Role | File | Job |
|---|---|---|
| Planner | `agents/mihenk-planner.md` | Picks the profile. |
| Assessor | `agents/mihenk-assessor.md` | Rates how much thinking a job needs (level 0-4). |
| Reader | `agents/mihenk-reader.md` | Profile `heavy`, before anything else: lists the sentences of the specification that can be read two ways, with a scenario that tells the readings apart and the reading the text supports (`.mihenk/ambiguities.md`). The tester, modeler and solvers get one check per item. |
| Tester | `agents/mihenk-tester.md` | Writes a test from the specification alone: a reference model, long random sequences, limits and fault injection. Proves the test on its own model before it is used. |
| Modeler | `agents/mihenk-modeler.md` | Writes a second reference model from the specification alone, without seeing the tester's files. One of the voters on the tester's test. |
| Referee | `agents/mihenk-referee.md` | Decides whether a failing check follows the specification, in blind copies without the solution. |
| Solver | `agents/mihenk-solver.md` | Writes one complete solution; two solvers work independently. |
| Distinguisher | `agents/mihenk-distinguisher.md` | Writes a probe whose output differs between the two solutions (after S*), or reduces a failing check to a short concrete scenario. |
| Arbiter | `agents/mihenk-arbiter.md` | Decides which of two outputs the specification requires, in a blind copy without the solution. |
| Worker | `agents/mihenk-worker.md` | Fixes one bug until a given command passes, then stops. |
| Breaker | `agents/mihenk-breaker.md` | Read-only on the source. Writes tests that prove a violation, reports early. A defect it reports in the shared harness goes to the tester. |
| Mutator | `agents/mihenk-mutator.md` | Experimental, off by default: writes small faults of the solution, so the driver can find what the tests miss (see [Mutation testing](#mutation-testing-experimental)). |
| Architect | `agents/mihenk-architect.md` | Called only when a bug resists two fixes. Decides how the design must change. Works in a copy of the workspace; only its `design-change.md` comes back. Its time limit follows its thinking budget and is extended while it is still working without having written its file; if it is stopped anyway, the end of its output is passed on as a draft. |
| Goal checker | `agents/mihenk-checker.md` | After the tests pass, checks that the change does what the task asked. |
| Reporter | `agents/mihenk-reporter.md` | Writes the final report from the run's facts, in the task's language. |
| Coder | `agents/mihenk-coder.md` | Profile `single` only: the plain single agent, for comparison. |
| Reviewer, merger | `agents/mihenk-reviewer.md`, `agents/mihenk-merger.md` | Profile `review`: two independent answers, disagreements checked in the code. |

**Language.** Every working role thinks and writes in English, where the model is strongest. Only the user-facing results (the final report and the answer of a review) are written in the language of the task, so a Turkish task gets a Turkish report and an English task an English one.

Every role starts with an empty context. Roles share files in `.mihenk/`. The tester's, modeler's and solvers' results are cached by a hash of everything they depend on (`--no-cache` forces a fresh run).

## Usage

Needs OpenCode 2.x, Python 3 (standard library only) and git; `--sandbox` also needs bubblewrap. The script copies `agents/` into a private OpenCode home for each run, so your own configuration is not touched.

```bash
python3 mihenk.py run benchmark/kvstore --minutes 120 --sandbox            # the planner picks a profile
python3 mihenk.py run myproject --profile review --question "How does X work?"
python3 mihenk.py resume ~/mihenk-runs/<run>                               # continue a stopped run
```

A run writes a checkpoint, `state.json`, once its solutions are chosen, before every round of the fix loop and after the goal check. `Ctrl+C` or `kill` stops the running roles and prints the `resume` command. `resume` continues from the last checkpoint: the workspace goes back to the checkpoint's commit, scratch files are removed, the role files are installed from the current driver (so a fix to the driver or a role file applies to the rest of the run), and the role that was running when the run stopped starts again. The original time limit counts from the run's start; `--minutes` gives a new limit counted from now. A resume, and whether the driver changed since the checkpoint, is written to the log and to the final report.

The project directory holds the task, the interface files and a `mihenk.json`:

```json
{
  "task": "TASK.md",
  "editable": ["kv.c"],
  "basic_test": "make test",
  "test_template": "cc -std=c11 -Wall -Wextra -O2 kv.c flash_sim.c {file} -o {bin} && ./{bin}",
  "model": "colab/qwen4",
  "model_parallel": "colab/qwen4",
  "parallel": 3,
  "context": 262144,
  "context_parallel": 262144
}
```

Optional settings:

| Key | Default | Meaning |
|---|---|---|
| `parallel` | 2 | Requests the model server runs at once: `2` (for example a desktop GPU with 2 × 256K), `3` (Colab with 3 × 256K) or `"auto"` (asked from the server: llama.cpp and Basalt `/props`, or a `slots`/`max_running` field in `/health`; 2 if it does not say). If the server reports fewer slots than asked, the run uses the server's number and logs a warning. With 2 slots the four first jobs (tester, modeler, two solvers) share two slots and the first phase takes longer; nothing else changes. |
| `upstream_wait_minutes` | 20 | If the model server goes away (a Colab tunnel closed or changed its address), the run waits this long, then stops with a `resume` command. This also works while a role is running: the proxy holds its requests, its clock stops, and it continues in the same session. The address is read from `~/.config/opencode/opencode.jsonc` again, so after a tunnel change `bash colab/connect.sh <new address>` is enough; the run does not need a restart. |
| `upstream_poll_seconds` | 30 | How often an absent model server is probed. |
| `upstream_hold_seconds` | 240 | How long the proxy holds one request during an outage before OpenCode gets an error and retries. 0 turns holding off. |
| `solvers` | from the profile | Number of solvers (0, 1 or 2). With fewer slots than first jobs (tester, modeler, solvers) one job waits for a slot; `1` saves that time but gives up the comparison of two solutions. |
| `solver_recovery_minutes` | 30 | Time limit for a solver's second pass after its solution failed the basic test. A solution that still fails is dropped when the other one passes. |
| `vote_max_minutes` | 120 | After this time the vote settles no further suspicious test checks; they stay in the gate. |
| `breaker_focus` | true | Odd breaker rounds from the third on start from different sections of the specification (its `##`/`###` headings). Every round is also told what earlier rounds found. |
| `breaker_rescue` | true | A breaker that was stopped at its limit, or reported a bug its test does not show, gets a follow-up of at most `breaker_rescue_minutes` (15) to turn its finding into a test. |
| `breaker_audit` | true | Even breaker rounds audit the specification rule by rule instead of attacking the code: all roles share one model, so a shared misreading passes every own test. |
| `role_models` | none | A model per role, for example `{"modeler": "other/model", "solver": "other/model"}`. With one model for every role the heavy profile's voters share its misreadings of the specification; the run log warns about it. A list gives each member of a pair its own model: `{"arbiter": ["colab/qwen4", "colab/inkling"]}` (also `referee`, and `solver` for a and b). |
| `second_model` | auto | The second model used by all two-model profiles (`heavy`, `medium`, `light`, `review`), e.g. `"colab/inkling"`; auto-discovered from the server or OpenCode config if omitted. `role_models` overrides single roles. |
| `cross_break_minutes` | 20 | `heavy`: time limit of each model's attack on the other one's solution. A test written by then still counts. |
| `cross_break_checks` | 12 | `heavy`: failing checks of the cross attack that the referees judge, all in one batch; more stay in the gate unjudged. |
| `choose_max_minutes` | 120 | `heavy`: no new improvement round starts after this time. |
| `improve_rounds` | 2 | `heavy`: how often both authors improve their solutions when the two models do not choose the same one. |
| `perf_budget` | none | Seconds a test may take: one number for every test, or `{"tester": 30, "breaker_*": 20}` by test name. A slower test is a failure `perf:<test>` that a worker fixes like any other. |
| `score_repeat` | 1 | How many times the external scorer (`--score-cmd`) runs after each accepted change; its time is logged. |
| `breaker_max_minutes` | none | Time limit for all breaker rounds together. Breaker rounds also stop after two bugs in a row that the breakers found and the workers could not fix. |
| `budget_timeout_roles` | `["architect"]` | Roles whose time limit is at least 1.5 x their thinking budget at the measured speed. |
| `architect_max_minutes` | twice its limit | Upper limit of the architect's extensions (10 minutes each, while it is active and has not written `design-change.md`). |
| `test_timeout` | 120 | Seconds one test may run before it counts as crashed (all its checks failing). Raise it for tasks whose tests are long by nature, such as performance tests; otherwise a slow but correct solution loses to a fast but weaker one. |
| `mutation_rounds` | 0 | Experimental: mutation rounds per run; 0 turns mutation testing off. See [Mutation testing](#mutation-testing-experimental). |
| `mutation_count` | 25 | Mutants the mutator writes per round. |
| `mutation_batch` | 5 | Surviving mutants per tester job. |
| `mutation_max_survivors` | 15 | Surviving mutants sent to the tester per round. |

Each run writes to `~/mihenk-runs/<time>/`: `log.txt`, `events.jsonl`, every role's output in `reports/`, the final code in `work/` (a git repository with one commit per accepted fix) and the two solutions in `sol_a/` and `sol_b/`. With `--score-cmd` an external scorer, for example a hidden test, runs outside the sandbox after every accepted change.

With `--sandbox`, each role sees only its own working directory. The two solvers cannot see each other.

The tester's model and the modeler's model are swapped in for the editable source by renaming it in `test_template`. If the test command does not name the source (for example `make test`), set `"model_template"` with `{file}`, `{bin}` and `{model}`; the run stops with a clear message otherwise.

Known limits of the isolation:
- Referees and the arbiter work in copies that do not hold the solution source. The tester works in the project; for new code the source is still a stub, for a change to existing code it must build against the real code. A `read: deny` rule alone does not stop a role with a shell from reading a file.
- The sandbox keeps the network: the roles reach the model server through it. OpenCode's web search is denied, but a shell command could still reach the network.

## Two models (default for all profiles except `single`)

Both models work from the specification, independently:

1. Each writes a test with its own reference model, and a solution.
2. Every test runs on both solutions. A check that most of the independent implementations fail is settled by two arbiters, one per model; a wrong check is repaired (first test) or leaves the gate (second test).
3. Each model reads the other one's solution and tries to break it with a test, which then runs on both solutions.
4. The solution with fewer failing rules is kept. If they are equal, a jury of both models reads both solutions without knowing the authors. If the jurors do not name the same one, each author improves its own solution from the findings (undone if a test gets worse) and the choice starts again, `improve_rounds` times at most; then the test result decides.
5. In the fix loop the breakers alternate between the models, and a bug that two attempts did not fix goes to the other model's architect and worker.

A verdict of a pair counts only when both models give it; when they disagree the check leaves the gate, as with two disagreeing judges of one model. A judge that gives no verdict is asked once more.

- The model server (Basalt with two models in its config) holds one model at a time and loads another on request. Mihenk therefore groups parallel jobs by model, asks all probes of the vote first and all arbiters after them, and has the model loaded (`POST /v1/load`) before a role starts, so that the load counts against no role's time limit.
- Each model may have its own number of slots; Mihenk asks the server after the first load.
- At the end the log gives calls, tokens and minutes per model, the number and time of the swaps, and how often the two models disagreed. `events.jsonl` holds every pair of verdicts.

```json
{ "model": "colab/qwen4", "model_parallel": "colab/qwen4", "second_model": "colab/inkling", "parallel": 3 }
```

Start it on a Colab L4:

1. Open [`colab/qwen4_inkling_basalt_l4.ipynb`](https://colab.research.google.com/github/coskunergan/mihenk/blob/main/colab/qwen4_inkling_basalt_l4.ipynb), select the L4 GPU and run its single cell. It installs both models, starts them and opens a tunnel.
2. `bash colab/connect.sh https://XXXX.trycloudflare.com` adds both models to the OpenCode configuration.
3. `python3 mihenk.py run benchmark/kvstore --config benchmark/kvstore/colab-hibrit.json --minutes 0 --sandbox`

Details and measured speeds: [colab/README.md](colab/README.md).

## Mutation testing (experimental)

All tests passing does not mean the tests are strong: in a `heavy` run on the benchmark every internal check passed while 14 of 38 hidden checks still failed. Mutation testing measures the tests instead of the code. It is new in 5.0, off by default (`"mutation_rounds": 0`), and with 0 a run calls exactly the same roles as 4.9.

With `"mutation_rounds": 1` or `2`:

1. **When.** Round 1 runs the first time every test passes, before the first breaker round. Round 2 runs after the breaker rounds, before the goal check.
2. **Mutants.** The mutator, working in a copy, writes small realistic faults of the solution (`mutation_count`, default 25): an off-by-one, a weakened check, a skipped recovery step. Each one names the sentence of the specification it breaks. At least half come from the lines that accepted fixes changed (`git diff` since the chosen solution), where the tests are most likely to be blind.
3. **Run.** The driver applies each mutant in its own copy and runs every test. A mutant is *killed* when a check that passes on the accepted code fails. Mutants that crash a test, time out or do not build are counted apart and go no further. Every test gets five times its normal time, at least 10 s.
4. **Survivors.** The tester gets the surviving mutants, a few at a time, and writes a new test file (`breaker_m<round><letter>`) whose expected values come from the specification, not from the current code. It cannot read the solution files; it sees only the lines each mutant changes (original and mutated text). A file stays only if it kills one of its mutants or fails on the accepted code; otherwise the tester gets one more attempt.
5. **Judging.** A new check that fails on the accepted code goes to the two referees, like a breaker's check. A right one becomes the next bug for the workers; a wrong one leaves the gate.

The log has one line per mutant and a summary per round; the final report gives the mutation score. A round is estimated at one to two hours on a Colab L4 (not yet measured).

What it does not do: mutants come from the existing code, so a feature the code lacks, or a sentence that every role reads the same wrong way, stays invisible. The specification-audit breaker rounds are still there for that. Whether mutation rounds raise hidden-test scores is not yet measured; compare several runs with `0` and `2` before turning it on by default.

## Tests of the driver

`tests/test_driver.py` checks the driver's decisions with fake roles, without a model server or a compiler. Each failure mode found in a real run has its own test, so it does not come back.

```bash
python3 -m unittest discover -s tests -v
```

## Benchmark

`benchmark/kvstore/` contains a power-fail-safe key-value store on simulated NOR flash (4 × 2048-byte sectors, 2 KB RAM, transactions, wear levelling, power cuts at any write or erase). The task text (`TASK.md`) is in Turkish; it is kept unchanged so that results stay comparable. The hidden test (38 checks) is intentionally not published, so that it stays useful.

Results on the hidden test vary a lot from run to run, so a single run says little; compare several runs before drawing a conclusion.

| Setup | Version | Hidden checks passed | Time |
|---|---|---|---|
| Single agent, `Qwen4-35B-A3B`, effort low | — | 31 / 38 | 11 min |
| Single agent, `Qwen4-35B-A3B`, effort default | — | 34 / 38 | 62 min |
| Mihenk `single` (plain coder, thinking budgets) | early | 27 / 38 | 17 min |
| Mihenk `heavy`, one model | early | 35 / 38 | 73 min |
| Mihenk `heavy`, two models (Qwen4 + Inkling 2 Mini, Colab L4) | 4.7 | 34 / 38 | 23.8 h |
| Mihenk `heavy`, two models (Qwen4 + Inkling 2 Mini, Colab L4) | 4.9 | 24 / 38 | 17.5 h |

## Credits

The core idea comes from the GVS5H paper ([arXiv:2608.26480](https://arxiv.org/abs/2608.26480), [code](https://github.com/slee-persis/GVS5H)). Other ideas and lessons come from [Anthropic](https://anthropic.com/engineering/effective-harnesses-for-long-running-agents), [OpenAI](https://developers.openai.com/blog/run-long-horizon-tasks-with-codex), [Cognition](https://cognition.ai/blog/dont-build-multi-agents), [Hermes Agent](https://github.com/NousResearch/hermes-agent) and [obra/superpowers](https://github.com/obra/superpowers); the distinguisher follows S* ([arXiv:2502.14382](https://arxiv.org/abs/2502.14382)) and the independent tester AgentCoder ([arXiv:2312.13010](https://arxiv.org/abs/2312.13010)).
