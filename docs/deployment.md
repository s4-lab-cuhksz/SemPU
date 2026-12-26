# Deploy SemPU

## Install and verify

From the repository root:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.lock
python -m pip install .
python -m unittest discover -s tests
```

The container in the README uses Python 3.12 and runs as UID 10001. Give this user write access to the task workspace. The agent can execute shell commands there. Mount a dedicated task directory and supply model credentials through the environment.

## Native parallel execution

Configure two chat-completions roles. `MODEL_BASE_URL` is the task service root ending in `/v1`. [Serve the R5 LoRA](../models/qwen3-8b-value#serving-r5) on the prediction host and set `SEMPU_PREDICTOR_ENDPOINT` to its full URL ending in `/v1/chat/completions`. The default model, `Qwen3-8B-R5`, receives a compact projection of the verified frontier and returns `{"worth_parallel":true}` or `{"worth_parallel":false}`. The runtime retains the full evidence ledger, applies safety checks and sets the admissible width.

```sh
# Set the URLs, keys and model IDs for your services in your shell.
# The input workspace contains the user's task files and public requirements.
docker run --rm --env-file deploy/native.env \
  -e MODEL_BASE_URL -e MODEL_NAME -e MODEL_API_KEY \
  -e SEMPU_PREDICTOR_ENDPOINT -e SEMPU_PREDICTOR_API_KEY \
  -e SEMPU_SUMMARY_BASE_URL -e SEMPU_SUMMARY_MODEL -e SEMPU_SUMMARY_API_KEY \
  -v "$PWD/workspace:/workspace" sempu:rc \
  'Implement the requirements in the workspace' --workspace /workspace \
  --parallel-v2 active --parallel-v2-max-expansions 2 --max-parallelism 8 \
  --max-subtasks 8 --max-steps 160 --require-file-branch-contract --quiet-trace \
  --trace-path /workspace/.sempu/events.jsonl
```

Use addresses reachable from the container. The task model must support OpenAI-compatible tool calls. The native task transport requests thinking off. Starting the agent does not start a GPU service. A failed prediction or invalid reply cannot authorize a wave.

For a custom R5 service alias, pass `--predictor-model ALIAS --predictor-protocol r5`. For the historical V51 predictor, pass `--predictor-model Qwen3-32B --predictor-protocol value_v2`. Legacy model IDs retain the cumulative input and required `reason` field by default. The corresponding environment variables are `SEMPU_PREDICTOR_MODEL` and `SEMPU_PREDICTOR_PROTOCOL`. Clear old overrides when switching to the default.

The native profile implements H3 through an evidence snapshot plus appended deltas. It checks a 131,072-character final budget, rebuilds after 12 effective delta batches, and schedules C4 summarization every four successful report commits. The auxiliary role also compresses long business narration. Set its base URL, model and key to use a separate service. Otherwise it uses the task service. The root report receives the projection and business execution retains its own message history.

To use the V51 public-check protocol, provide a task with a trusted, executable `check.py` and the public component structure it expects, then add `-e SEMPU_PUBLIC_CHECK=1 -e AGENT_RUNTIME_OUTPUT_GUARD=1` to the container command. This entry point fingerprints the supplied public checker. Keep hidden grading assets outside the execution workspace. For generic workspaces the CLI also accepts `--validation-command`, `--acceptance-command`, and artifact contracts as described by `sempu --help`.

For serial work, select `--parallel-v2 off --no-subtasks`. Runtime trace output may contain prompts, tool arguments and file contents. Review task traces before publishing.

## GLM-5.3 thinking low

The optional [GLM profile patch](../profiles/glm-low/runtime.patch) carries the historical handshake batching, stable business projection, thinking-compatible speculation, branch proof reuse and report contract. To deploy, apply it in a separate clean checkout and build a separate tag:

```sh
git apply --check profiles/glm-low/runtime.patch
git apply profiles/glm-low/runtime.patch
docker build -t sempu:glm-low .
```

Use the native launch example with the new tag, `MODEL_BASE_URL=https://open.bigmodel.cn/api/paas/v4`, `MODEL_NAME=glm-5.3`, your `MODEL_API_KEY`, and the container flags `-e SEMSERVE_HANDSHAKE_BATCHING=1 -e AGENT_RUNTIME_FORBID_REASONING=false -e AGENT_RUNTIME_REASONING_MODE=on -e SEMSERVE_GLM_REASONING_EFFORT=low`. The executor adapter writes `thinking.type=enabled` and `reasoning_effort=low` on the outgoing GLM request. Set the separate summary model endpoint and credentials for this profile. Once the patched package is installed, run `python profiles/glm-low/check.py` to check the wire configuration offline.

## Provenance and scope

The kernel came from `semserve-runtime:rootarm2`. The source map lists the original digests of the image modules and mounted controller/verification files. The release reorganizes imports and wires these components to a portable CLI. This candidate ships the native runtime and the Codex CLI host adapter. See [Evaluation tasks](../README.md#evaluation-tasks) for task sources, results, and traces.
