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

## Inference

Install a suitable GPU build of PyTorch plus Transformers 4.57.1, PEFT 0.17.1, and Accelerate 1.10.1. The base weights and tokenizer are loaded separately at the pinned revision.

```sh
python models/qwen3-8b-value/predict.py --packet /path/to/compact-frontier.json
```

The packet fields are `schema`, `original_task`, `execution_backend`, `frontier`, `branch_profiles`, and `runtime`. Use the frozen training messages for concrete input examples. The adapter returns only the decision; it does not generate a free-text rationale. The native value_v2 service has a different request/response contract, so a serving bridge must project its request to the compact schema and map the returned decision. Runtime legality checks, width selection, permissions, and dispatch remain outside the model.
