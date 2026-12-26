# Codex CLI host adapter

This adapter uses the existing Codex thread and tool infrastructure. A dedicated report requests structured frontier information, the host validates candidates, and an accepted plan is dispatched through Codex's own Fork and Join machinery.

The patch targets the upstream `rust-v0.164.0` tag, commit `6aaac694803004a63c6f393d153c96d22521a6b9`. In a clean checkout of [openai/codex](https://github.com/openai/codex), run:

```sh
cd codex-rs
# Set SEMPU_ADAPTER to the absolute path to this adapter directory.
git apply --check "$SEMPU_ADAPTER/patch-modified.diff"
git apply "$SEMPU_ADAPTER/patch-modified.diff"
cp -R "$SEMPU_ADAPTER/patch-new/." .
cargo check -p codex-core
```

The patch includes the local host integration on top of the archived SemanticParallel commit. Its source digests are in the [source map](../../docs/upstream-files.json). The host has its own predictor adapter and feature coverage. The Python `value_v2` and public-check deployment instructions apply to the native runtime. Upstream Codex [license](upstream/LICENSE) and [notices](upstream/NOTICE) accompany the adapter.
