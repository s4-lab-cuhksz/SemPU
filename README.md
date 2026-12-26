# SemPU

**[Quick start](#quick-start) · [Supported hosts](#supported-hosts) · [Deployment](docs/deployment.md) · [Examples](examples/traces/u59/) · [Trace archive](https://github.com/s4-lab-cuhksz/SemPU-Traces) · [Contributing](CONTRIBUTING.md)**

SemPU helps an LLM agent find independent work as a task unfolds. For example, once an interface is known, one item can implement a feature while another writes its tests. The runtime checks evidence, dependencies and write permissions, launches compatible items in a wave, and returns their results to the main agent at Join.

The native runtime and all host integrations are available on `main`. Start with the [desktop plugin](adapters/deepseek-harness/desktop-plugin/) to use an existing DeepSeek Harness session, or run the standalone agent below.

## Quick start

With Docker running, try the native tool loop without an API key.

```sh
git clone https://github.com/s4-lab-cuhksz/SemPU.git
cd SemPU
docker build -t sempu:rc .
docker run --rm --network none sempu:rc 'Check the tool round trip' --provider deterministic-smoke --quiet-trace
```

The smoke run executes a shell tool and feeds its result into the next model turn. The [deployment guide](docs/deployment.md) covers Linux with Python 3.11 or 3.12, a model-backed run, the predictor contract, public checks and the optional GLM profile.

## Supported hosts

| Host | Entry point | Use it for |
| --- | --- | --- |
| Native SemPU | [Runtime](src/sempu/) · [Deployment](docs/deployment.md) | Run the agent loop with frontier discovery, configurable value prediction and Fork/Join. |
| Codex CLI | [Rust adapter](adapters/codex-cli/) | Apply the host changes to the pinned Codex revision. |
| DeepSeek Harness Desktop | [Plugin v0.2.9](adapters/deepseek-harness/desktop-plugin/) | Build an installable plugin using the session model. A valid Offer requires a plan. No separate value model is called. |
| DeepSeek Harness Agent Team | [Runtime profiles and gateways](adapters/deepseek-harness/) | Reconstruct either of the two recorded control-recovery profiles. |
| Nanobot | [Portable runner and GLM gateway](adapters/nanobot/) | Run the Nanobot integration or inspect the pinned GLM configuration. |

## Parallel-value model

Native SemPU defaults to `Qwen3-8B-R5` (LoRA `checkpoint-105`) when using an online value predictor. [Serve the adapter](models/qwen3-8b-value#serving-r5) and configure `SEMPU_PREDICTOR_ENDPOINT`. The model returns a boolean. The runtime checks legality and chooses the allowed width. [Deployment](docs/deployment.md#native-parallel-execution) also covers the legacy V51 protocol.

The [Qwen3-8B R5 parallel-value LoRA](models/qwen3-8b-value) includes the selected adapter and pinned base revision. The [R5 training artifact](training/value-r5) contains 448 training frontiers, 43 frozen validation records, the epoch schedule, and the paper's 31-frontier evaluation summary.

## Runtime modules

| Directory | Responsibility |
| --- | --- |
| [frontend](src/sempu/frontend) | Evidence ledger, dedicated frontier report, H3 snapshots and deltas, C4 history summaries |
| [middleend](src/sempu/middleend) | Value prediction, compatibility and width admission, Offer policy |
| [backend](src/sempu/backend) | Plan checking, item ownership, Fork context, execution DAG, Join, speculative generation and inference control |
| [verification](src/sempu/verification) | Delivery checks, public root checks, self-check SDK, recovery and deadlines |
| [providers](src/sempu/providers), [tools](src/sempu/tools), [MCP](src/sempu/mcp) | Model transports and workspace tools |
| [runtime](src/sempu/runtime.py) | Main and child agent loops, tool dispatch, issue and integration |
| [adapters](adapters/) | Host-specific code, installation guides and compatibility tests |

The [source map](docs/upstream-files.json) records the original file digests for the V51 image and its run-time mounts.

## Evaluation tasks

Our [evaluation tasks](https://github.com/xi474/benchmark/blob/release/TASKS.md) are based on SWE-bench (Verified and Pro), Terminal-Bench, MS-Eval, and GAIA2 (public mini/validation split). We standardized the scoring interface to simplify automated grading across tasks.

[Full benchmark results and traces](https://github.com/xi474/benchmark/tree/release/results/sempu)

## Execution traces

Start with [three annotated DAGs](examples/traces/u59/) to see how items are issued and joined across waves. The [event logs and item indexes](https://github.com/s4-lab-cuhksz/SemPU-Traces/tree/main/examples/u59) and the [desktop plugin comparisons](https://github.com/s4-lab-cuhksz/SemPU-Traces/tree/main/comparisons/dsh-desktop-v0.2.9) live in SemPU-Traces.

The lab's [SemPU-Traces archive](https://github.com/s4-lab-cuhksz/SemPU-Traces) contains linked parent and child logs from native SemPU, Codex CLI and DeepSeek Harness. [Browse by experiment](https://github.com/s4-lab-cuhksz/SemPU-Traces/blob/main/COHORTS.md), [explore multi-wave runs](https://github.com/s4-lab-cuhksz/SemPU-Traces/blob/main/MULTIWAVE.md) or [filter the run index](https://github.com/s4-lab-cuhksz/SemPU-Traces/blob/main/index.csv) by task, model and outcome.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for offline tests and the pull request workflow. Use [GitHub Issues](https://github.com/s4-lab-cuhksz/SemPU/issues) for questions and reproducible bug reports.

[xi474](https://github.com/xi474) maintains SemPU. [Haotian Zhu (@horacezoe)](https://github.com/horacezoe) contributed the DeepSeek Harness and Nanobot integrations.

## License

Copyright 2026 SemPU Authors

The SemPU source code and the [Qwen3-8B R5 LoRA adapter weights](models/qwen3-8b-value/adapter_model.safetensors) are licensed under the [Apache License 2.0](LICENSE). The [Qwen3-8B base model](https://huggingface.co/Qwen/Qwen3-8B) is distributed separately under its own Apache 2.0 license.

Third-party components retain their original licenses and copyright notices. See [NOTICE](NOTICE), the [Codex CLI adapter](adapters/codex-cli/README.md) and the [Nanobot notices](adapters/nanobot/portable/NOTICE.md).

The software license excludes training and evaluation records, benchmark materials and example traces. For archived runs, see the [SemPU-Traces data license](https://github.com/s4-lab-cuhksz/SemPU-Traces/blob/main/DATA_LICENSE.md).
