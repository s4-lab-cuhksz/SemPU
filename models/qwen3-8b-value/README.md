# Qwen3-8B R5 parallel-value adapter

The current adapter is R5 `checkpoint-105` (epoch 3, update 105). It predicts a boolean parallel-value decision for a runtime-admitted compact frontier.

| Property | Value |
| --- | --- |
| Base | Qwen/Qwen3-8B |
| Base revision | b968826d9c46dd6066d109eabc6255188de91218 |
| LoRA | rank 16, alpha 32, q_proj/v_proj |
| Parameters | 7,667,712 in 144 tensors |
| Adapter SHA-256 | 1168b889428cca809fd7eb075fd07485a2272fdbaff51bd0fc1590ea2ef6e1f7 |
| Input | semserve.value8b.compact.v1 |
| Output | {"worth_parallel": true} or {"worth_parallel": false} |

The [R5 data and training directory](../../training/value-r5) explains the 448-frontier pool, fixed 43-record validation set, rotating epoch sampling, and validation-based checkpoint selection. The current paper diagnostic has 31 frontiers and 77.42% decision accuracy; its aggregate counts are [recorded separately](../../training/value-r5/evaluation/paper-diagnostic-31.json).

## Serving R5

Native SemPU uses `Qwen3-8B-R5` as the served model ID. From the repository root on a GPU host with [vLLM LoRA support](https://docs.vllm.ai/en/latest/features/lora/), check the adapter and start the prediction endpoint with the [pinned base and tokenizer](https://docs.vllm.ai/en/latest/cli/serve/).

```sh
python -B training/value-r5/verify_dataset.py &&
vllm serve Qwen/Qwen3-8B \
  --revision b968826d9c46dd6066d109eabc6255188de91218 \
  --tokenizer-revision b968826d9c46dd6066d109eabc6255188de91218 \
  --enable-lora --max-lora-rank 16 \
  --lora-modules "Qwen3-8B-R5=$PWD/models/qwen3-8b-value" \
  --dtype bfloat16 --max-model-len 8192 --host 127.0.0.1 --port 39232
```

For an agent on the same host, set `SEMPU_PREDICTOR_ENDPOINT=http://127.0.0.1:39232/v1/chat/completions`. For Docker or remote execution, use a reachable private endpoint and pass `SEMPU_PREDICTOR_API_KEY` when required. See the [runtime deployment guide](../../docs/deployment.md#native-parallel-execution).

## Single-packet inference

Install a suitable GPU build of PyTorch plus Transformers 4.57.1, PEFT 0.17.1, and Accelerate 1.10.1. The base weights and tokenizer are loaded separately at the pinned revision.

```sh
python models/qwen3-8b-value/predict.py --packet /path/to/compact-frontier.json
```

The packet fields are `schema`, `original_task`, `execution_backend`, `frontier`, `branch_profiles`, and `runtime`. The [runtime projection](../../src/sempu/middleend/r5.py) preserves the admitted items in Offer order, marks missing estimates as null and counts completed waves from successful Join events. R5 returns a decision only. The runtime leaves the rationale empty and retains control of width, permissions and dispatch.
