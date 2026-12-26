# R5 parallel-value post-training

R5 uses a synthetic training pool and a fixed empirical validation set. The current evaluation summary is the 31-frontier diagnostic reported in the paper.

| Partition | Records | Positive | Negative | Use |
| --- | ---: | ---: | ---: | --- |
| Synthetic training pool | 448 | 224 | 224 | Optimization |
| Frozen validation | 43 | 8 | 35 | Checkpoint selection |
| Paper diagnostic | 31 | 15 | 16 | Reported evaluation |

The 448 frontiers cover 32 scenario families and 1,056 candidate items. They include 64 contrastive pairs. Codex supplies expected scheduling-value labels from the stated task conditions; these are not measured end-to-end gains. The annotations retain provenance and labeling explanations. Model training uses only the decision JSON. The frozen validation set retains 18 historical and 25 later paired-execution examples. It was preserved from the preceding data version, not split from the synthetic pool. No identical model input overlaps training and validation.

## Sampling and selected model

Each epoch presents all 224 positive examples and a disjoint subset of 56 negatives. Four negative subsets rotate twice over eight epochs: each positive is presented eight times, each negative twice. The full schedule has 2,240 presentations, 35 updates per epoch, and 280 updates. The 8:2 ratio is the within-epoch positive/negative sampling ratio, not a training/validation split.

Validation selected `checkpoint-105`, epoch 3. That selected checkpoint received 840 presentations covering 392 distinct frontiers. The full training pool remains 448. Selection maximizes positive-class F1, then recall, lower false-positive rate, and earlier step. `selection.json` records the validation metrics and model hash.

The LoRA uses Qwen3-8B, rank 16, alpha 32, q_proj/v_proj, BF16, AdamW at 2e-5, effective batch size 8, clipping 1.0, sequence limit 8192, and seed 20261128. It continues the pinned prior adapter with a fresh optimizer. Inference is greedy with at most 32 new tokens.

## Files

- `data/`: 448 training messages, 43 validation messages, annotations, and contrastive pair catalog.
- `training_config.json`, `order.json`, `split_audit.json`: frozen configuration and the actual eight-epoch update schedule.
- `train_reference.py`, `pilot_common.py`, `stage_run.py`: the reference training loop and portable staging helper.
- `training_loss.csv`, `selection.json`: completed-run optimization and selection records.
- `evaluation/paper-diagnostic-31.json`: paper-reported aggregate counts: 24/31 correct (77.42%), 15/15 beneficial accepted, 9/16 low-value rejected (56.25%), and 31/31 valid outputs. Per-frontier inputs for this diagnostic are not bundled here.
- `../../models/qwen3-8b-value/`: the selected R5 adapter and inference example.

## Offline verification

From the repository root, use Python 3.10 or later:

```sh
python training/value-r5/verify_dataset.py
```

This verifies file hashes, partition counts, exact-input separation, annotations, the sampling schedule, selected adapter identity, and consistency of the diagnostic aggregate counts. It does not run model inference.

## Reproduce optimization

Use a clean GPU run directory and the pinned Qwen3-8B base model revision from `training_config.json`. The recorded environment used PyTorch 2.5.1/CUDA 12.1, Transformers 4.57.1, PEFT 0.17.1 and Accelerate 1.10.1. Install a compatible GPU build of PyTorch and these packages first.

```sh
python training/value-r5/stage_run.py /absolute/path/to/r5-run
python /absolute/path/to/r5-run/train_reference.py --model /absolute/path/to/pinned-Qwen3-8B
```

The staging helper copies only training and validation inputs and the frozen schedule. It restores the warm-start adapter from the repository's pinned pre-R5 revision, checks its bytes, and leaves the current R5 release untouched. Fetch the indicated historical revision if a shallow checkout does not contain it. The reference loop writes new checkpoints into the run directory. The staged GPU loop has not been rerun for this packaging change.
