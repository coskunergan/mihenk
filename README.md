<p align="center"><img src="assets/mihenk.jpg" alt="Mihenk: a touchstone between two models, Qwen4 and Inkling" width="820"></p>

# Mihenk

*Mihenk* is Turkish for touchstone, the stone used to test whether gold is real. Version 5.0.4.

A local LLM often says "done" while its code is still wrong. Mihenk does not take its word for it. Two local models write tests and solutions from the specification on their own, then test and attack each other's work, and a change is kept only when the tests say it is better.

- **Local:** runs against any OpenAI-compatible model server, on your own GPU or a Google Colab L4.
- **Simple driver:** one Python script (standard library only) runs the loop. Each role runs as an [OpenCode](https://opencode.ai) agent with an empty context.
- **First target:** embedded C, power-fail-safe storage on NOR flash. Other languages are set up in `mihenk.json`.

## How it works

<p align="center"><img src="assets/flow.svg" alt="Flow of a heavy run: task, reader, two models write tests and solutions, cross-testing, choose, fix loop, gate" width="900"></p>

1. **Read.** A reader lists the sentences of the specification that can be read two ways.
2. **Write twice.** Each model writes a test, with its own reference model, and a solution, without seeing the other's.
3. **Cross-test.** Every test runs on both solutions, and each model tries to break the other's solution.
4. **Choose.** The solution with fewer failing rules is kept; on a tie, a jury of both models reads both blind.
5. **Fix.** Workers fix one bug at a time, breakers look for new ones, and an architect is called for a bug that resists two fixes.

Three rules keep the loop honest:
- **Only tests decide.** A change is committed only if fewer checks fail and nothing that passed now fails; otherwise it is reverted.
- **Tests are checked too.** A check most implementations fail goes to two judges, one per model, who never see the solution. It counts only if both agree.
- **Roles do not decide.** Workers cannot change tests; judges cannot see the code they judge.

## Mutation testing (experimental)

All tests passing does not mean the tests are strong. In one run every internal check passed while 14 of the 38 hidden checks still failed. Mutation testing checks the tests instead of the code.

<p align="center"><img src="assets/mutation.svg" alt="Mutation testing: the mutator plants small faults, every test runs on each, the tester writes checks for the survivors" width="900"></p>

Turn it on with `"mutation_rounds": 1` or `2` in `mihenk.json`. It is off by default, and with `0` a run is the same as before 5.0. Whether it raises the hidden-test score is not measured yet.

## Results

The benchmark (`benchmark/kvstore/`) is a power-fail-safe key-value store on simulated NOR flash: 4 × 2048-byte sectors, 2 KB RAM, transactions, wear levelling and power cuts at any write or erase. The task text is in Turkish and kept unchanged, so results stay comparable. The hidden test is not published, so that it stays useful.

Results on the hidden test (38 checks) vary a lot from run to run, so a single run says little; compare several runs before drawing a conclusion.

| Setup | Version | Hidden checks passed | Time |
|---|---|---|---|
| Single agent, `Qwen4-35B-A3B`, effort low | — | 31 / 38 | 11 min |
| Single agent, `Qwen4-35B-A3B`, effort default | — | 34 / 38 | 62 min |
| Mihenk `single` (plain coder, thinking budgets) | early | 27 / 38 | 17 min |
| Mihenk `heavy`, one model | early | 35 / 38 | 73 min |
| Mihenk `heavy`, two models (Qwen4 + Inkling 2 Mini, Colab L4) | 4.7 | 34 / 38 | 23.8 h |
| Mihenk `heavy`, two models (Qwen4 + Inkling 2 Mini, Colab L4) | 4.9 | 24 / 38 | 17.5 h |
| Mihenk `heavy`, two models (Qwen4 + Inkling 2 Mini, Colab L4), mutation rounds on | 5.0.2 | 33 / 38 | 19.3 h |

The 5.0.2 gain over 4.9 did not come from mutation testing: its first mutation round produced no mutants (fixed in 5.0.3), and the second found no bug in the solution.

## Quick start

Needs OpenCode 2.x, Python 3 and git; `--sandbox` also needs bubblewrap.

1. Open [`colab/qwen4_inkling_basalt_l4.ipynb`](https://colab.research.google.com/github/coskunergan/mihenk/blob/main/colab/qwen4_inkling_basalt_l4.ipynb) in Colab, select the L4 GPU and run its single cell. It installs both models, starts them and opens a tunnel.
2. Add both models to OpenCode:
   ```bash
   bash colab/connect.sh https://XXXX.trycloudflare.com
   ```
3. Run:
   ```bash
   python3 mihenk.py run benchmark/kvstore --config benchmark/kvstore/colab-hibrit.json --minutes 0 --sandbox
   ```

Other commands:

```bash
python3 mihenk.py run myproject --profile review --question "How does X work?"   # read-only answer
python3 mihenk.py resume ~/mihenk-runs/<run>                                     # continue a stopped run
python3 -m unittest discover -s tests -v                                         # tests of the driver
```

Each run writes its log, every role's output and the final code (one git commit per accepted fix) to `~/mihenk-runs/<time>/`.

Profiles, roles, every setting and the limits of the sandbox are described in [docs/REFERENCE.md](docs/REFERENCE.md). Colab setup and measured speeds are in [colab/README.md](colab/README.md).

## References

- **GVS5H**, the core idea: V. Gao, V. Khosrowshahi, A. Khosrowshahi, X. Sun, J. Lee, S. Lee. *GVS5H: Zero-Shot Self-Orchestration with Ledger-Based Control for Improved LLM Coding Performance.* 2026. [arXiv:2608.26480](https://arxiv.org/abs/2608.26480), [code](https://github.com/slee-persis/GVS5H)
- **S\***, the distinguisher: D. Li et al. *S\*: Test Time Scaling for Code Generation.* 2025. [arXiv:2502.14382](https://arxiv.org/abs/2502.14382)
- **AgentCoder**, the independent tester: D. Huang et al. *AgentCoder: Multi-Agent-based Code Generation with Iterative Testing and Optimisation.* 2023. [arXiv:2312.13010](https://arxiv.org/abs/2312.13010)

Mutation testing:
- R. A. DeMillo, R. J. Lipton, F. G. Sayward. *Hints on Test Data Selection: Help for the Practicing Programmer.* IEEE Computer, 1978. [doi:10.1109/C-M.1978.218136](https://doi.org/10.1109/C-M.1978.218136)
- Y. Jia, M. Harman. *An Analysis and Survey of the Development of Mutation Testing.* IEEE Transactions on Software Engineering, 2011. [doi:10.1109/TSE.2010.62](https://doi.org/10.1109/TSE.2010.62)
- A. M. Dakhel, A. Nikanjam, V. Majdinasab, F. Khomh, M. C. Desmarais. *Effective Test Generation Using Pre-trained Large Language Models and Mutation Testing* (MuTAP). 2023. [arXiv:2308.16557](https://arxiv.org/abs/2308.16557)
- C. Foster, A. Gulati, M. Harman, I. Harper, K. Mao, J. Ritchey, H. Robert, S. Sengupta. *Mutation-Guided LLM-based Test Generation at Meta.* 2025. [arXiv:2501.12862](https://arxiv.org/abs/2501.12862)

Other lessons came from [OpenAI](https://developers.openai.com/blog/run-long-horizon-tasks-with-codex), [Cognition](https://cognition.ai/blog/dont-build-multi-agents), [Hermes Agent](https://github.com/NousResearch/hermes-agent) and [obra/superpowers](https://github.com/obra/superpowers).
