# Contributing to SemPU

Start a short-lived branch from `main`. Keep shared execution changes in [src/sempu](src/sempu/) and host-specific changes in [adapters](adapters/). A new adapter should document its supported host version, how to run it, how it issues and joins items, and which tests run without a model key.

## Test a change

For the native runtime, install the [development dependencies](docs/deployment.md) on Linux, then run the suite from the repository root.

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests
```

For host changes, follow the corresponding guide.

- [Codex CLI](adapters/codex-cli/) lists the upstream revision and patch instructions.
- [DeepSeek Harness](adapters/deepseek-harness/) checks both profile manifests and the gateway.
- [Desktop plugin](adapters/deepseek-harness/desktop-plugin/) builds the package, compares its bytes to the recorded release and tests the host interface.
- [Nanobot](adapters/nanobot/) checks both runtime snapshots and provider contracts.

Keep the checksum-pinned snapshots reproducible. For a new release, document changes to the upstream revision, manifest or package version. Include regression coverage for changed behavior.

## Submit a pull request

Explain the change, affected hosts and test commands. Distinguish offline fixture tests from live model runs. Remove credentials, personal paths and private workspace content from examples. Keep raw execution records in [SemPU-Traces](https://github.com/s4-lab-cuhksz/SemPU-Traces) and link the relevant run from the PR. Preserve license files and attribution when importing upstream code.
