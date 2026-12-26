# Multi-wave execution traces

For further examples, see the [multi-wave catalog](https://github.com/s4-lab-cuhksz/SemPU-Traces/blob/main/MULTIWAVE.md) in [SemPU-Traces](https://github.com/s4-lab-cuhksz/SemPU-Traces). Each ZIP links the parent run to its item events and includes a manifest for verifying the recorded execution.

These three U59 runs passed the public and strict checks. Each wave begins when its first item starts and ends when the main agent joins the items. The diagrams show scheduling order. The timelines show when requests from different items were in flight at the same time.

| Run | Items per wave | API checks | Verifier checks | Peak concurrent items | Overlap |
| --- | --- | --- | --- | --- | --- |
| [Native · MP05 · Qwen3.8-Max](native-mp05-qwen38-max/dag.svg) | 3 → 2 | 21/21 | 32/32 | 3 | 109.4 s |
| [Native · MP16 · DeepSeek V4 Pro](native-mp16-deepseek-v4-pro/dag.svg) | 3 → 3 | 21/21 | 32/32 | 3 | 87.6 s |
| [Codex CLI + SP · MP05 · DeepSeek V4 Pro](codex-mp05-deepseek-v4-pro/dag.svg) | 4 → 4 → 4 → 4 | 21/21 | 32/32 | 2 | 178.9 s |

Overlap counts each interval with at least two distinct items making model requests once, regardless of how many requests overlap. It includes time in transit and waiting for a response. Measuring speedup would require a matched serial run.

## MP05 · Native runtime

The first wave extracts contacts from groups and mail and computes shared calendar time. After the first Join, the main agent issues two more items to implement ranking and the runner. The runner finishes first. Integrated validation follows the second Join.

[Wave index, request timeline and event logs](https://github.com/s4-lab-cuhksz/SemPU-Traces/tree/main/examples/u59/native-mp05-qwen38-max/)

![Two waves of contact extraction, ranking, and runner implementation](native-mp05-qwen38-max/dag.svg)

## MP16 · Native runtime

The first wave parses signatures, parameter documentation, and inheritance. The second wave implements the document aggregator, runner, and report generator concurrently. Generating the report still depends on the completed manifest.

This archived run used `spawn_subtasks`. Its task timeline excludes 720.55 seconds of audited infrastructure waits. The event log retains the original timestamps.

[Wave index, request timeline and event logs](https://github.com/s4-lab-cuhksz/SemPU-Traces/tree/main/examples/u59/native-mp16-deepseek-v4-pro/)

![Two waves of API documentation work](native-mp16-deepseek-v4-pro/dag.svg)

## MP05 · Codex CLI adapter

The first wave implements four components. Later waves revisit the same scopes to check contracts, repair the runner, and update loading and reporting. The four waves contain 16 item executions. The two MP05 traces illustrate different decompositions with different models and runtimes.

[Wave index, request timeline and event logs](https://github.com/s4-lab-cuhksz/SemPU-Traces/tree/main/examples/u59/codex-mp05-deepseek-v4-pro/)

![Four waves of contact ranking implementation, verification, and repair](codex-mp05-deepseek-v4-pro/dag.svg)

## Inspect a run

Follow the [walkthrough in SemPU-Traces](https://github.com/s4-lab-cuhksz/SemPU-Traces/tree/main/examples/u59/#inspect-a-run) to look up each item in the event logs. The DAGs use green for implementation, purple for verification, and orange for repairs.
