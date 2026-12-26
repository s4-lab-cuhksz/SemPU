# Nanobot + SP

This port runs the native Nanobot AgentLoop with SP frontier reporting, offer handling, private child workspaces, and verifier-backed delivery. The included solver and controller match the GPT-5.6 Luna Upstream59 `r2` run and its two final stream retries. The runtime policy is `codex-offer-component-readiness-v3` on `nanobot-ai==0.3.5`. [Source provenance](SOURCE-PROVENANCE.json) · [Attribution](NOTICE.md)

## Run the offline checks

Use WSL or Linux with Docker. From this directory, run the provider contract tests:

```sh
python3 -B tests/test_chat_meter.py -v
```

The tests use two fixture model IDs and different mode fields. They check named control calls, tool result history and unknown-usage handling without contacting a provider. The frozen solver image can run a full local smoke test if it is available in Docker:

```sh
work=$(mktemp -d /tmp/nanobot-sp.XXXXXX)
mkdir "$work/input"
python3 -B run_cell.py --offline --job examples/job.example.json \
  --provider examples/provider.example.json --workspace "$work/input" --output "$work/out"
```

The local response should complete the parent turn and publish the empty synthetic case. This command uses a `--network=none` solver and makes zero upstream model requests.

To prepare an image on a new host, run `docker build -t nanobot-sp-base:0.3.5 .`, inspect its ID with `docker image inspect --format '{{.Id}}' nanobot-sp-base:0.3.5`, and use that ID for the solver and example verifier. Set `solver_python` to `/usr/local/bin/python` for that image. The historical offline check used the frozen image ID in the example.

## Configure a different model

Copy [provider.example.json](examples/provider.example.json) to a local profile. Set the model ID and HTTPS Chat Completions endpoint. Set the provider's context ceiling, output ceiling, and actual reference prices. The example's zero prices are for the fixed offline fixture. Provide the API key as `NANOBOT_SP_API_KEY` in the host environment. The solver container communicates only with a metered local socket.

- `mode_fields` carries the provider's explicit mode selection, for example `{"reasoning_effort":"medium"}` or `{"enable_thinking":false}` when supported. `max_output_field` supports `max_tokens` and `max_completion_tokens`. Enable `omit_sampling_fields` for a model that rejects temperature and similar sampling parameters.
- Register response aliases explicitly. The host checks the response model and usage, preserves the original IDs in `tool_calls` and tool results, and records incomplete usage separately.
- This portable gateway uses non-streaming OpenAI-compatible Chat Completions with native function tools. The historical Luna matrix used an APIyi Responses bridge. Providers with another wire protocol, streaming-only usage, custom reasoning-history requirements or unsupported named tool choice need a matching metering adapter before a live run.
- The solver retains the historical parent/child generation and SP control limits. The profile can lower the outbound output ceiling and provides the host accounting context limit.

Prepare a trusted task registration based on [job.example.json](examples/job.example.json). The public workspace should contain only task inputs and starter files. Register the public input digests in `pinned_readiness_inputs`, the owned read and write sets and focused checks in `component_profiles`, and trusted Docker verification commands in `verification.recipes`. Use the `codex-offer-component-readiness-v3` policy and the registered offer fields for a matching configuration. Supply a fresh output directory with a short Linux path, because the host meter uses a Unix socket.

```sh
python3 -B run_cell.py --job job.local.json --provider provider.local.json \
  --workspace ./public-task --output /tmp/nanobot-sp-run
```

This launcher runs one cell. Place each run under the intended host-side admission and cost controls before expanding to a batch. Keep the solver image, task registration, verifier, model profile and metering semantics fixed across a comparison. Runtime evidence stays in the chosen output directory.
