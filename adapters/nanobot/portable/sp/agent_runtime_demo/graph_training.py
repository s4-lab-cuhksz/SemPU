from __future__ import annotations

import hashlib
import json
import random
import re
from collections import Counter, deque
from dataclasses import dataclass
from typing import Any, Iterable

from .planning import TaskPlan, parse_task_plan


SCHEMA_VERSION = "agent-graph-training/v1"
SYSTEM_PROMPT = (
    "You are an Agent Runtime planner. Return only the JSON arguments for one "
    "spawn_subtasks function call. Every child objective must be self-contained, "
    "dependencies must form a DAG, and policies must match the task semantics."
)

TRAIN_TOPOLOGIES = (
    "parallel_fan_in",
    "chain",
    "fork_join",
    "layered",
    "race",
    "validated_race",
)
OOD_TOPOLOGIES = (
    "diamond",
    "mixed",
    "best_score",
    "quorum",
    "deadline",
)

DOMAIN_LIBRARY: tuple[dict[str, Any], ...] = (
    {
        "slug": "agent_runtime",
        "zh": "Agent Runtime",
        "en": "agent runtimes",
        "dimensions": (
            ("dag_scheduling", "DAG规划、就绪队列与并行调度", "DAG planning, ready queues, and parallel scheduling"),
            ("failure_control", "失败传播、分支取消与恢复", "failure propagation, branch cancellation, and recovery"),
            ("join_semantics", "Join、验收和结果选择策略", "join, acceptance, and result-selection policies"),
            ("tool_lifecycle", "工具调用、副作用和生命周期管理", "tool calls, side effects, and lifecycle management"),
            ("state_persistence", "状态持久化、事件重放与检查点", "state persistence, event replay, and checkpoints"),
            ("provider_isolation", "Provider会话隔离和并发安全", "provider session isolation and concurrency safety"),
        ),
    },
    {
        "slug": "semantic_routing",
        "zh": "语义模型路由",
        "en": "semantic model routing",
        "dimensions": (
            ("intent_signals", "意图、领域与复杂度信号提取", "intent, domain, and complexity signal extraction"),
            ("model_selection", "强弱模型选择和回退机制", "strong/weak model selection and fallback"),
            ("route_stability", "多轮工具调用中的路由稳定性", "route stability across multi-turn tool calls"),
            ("gateway_boundary", "Semantic Router与Gateway职责边界", "the responsibility boundary between semantic router and gateway"),
            ("routing_evaluation", "路由准确率、成本和时延评测", "routing accuracy, cost, and latency evaluation"),
            ("model_cards", "模型能力卡与上下文约束", "model capability cards and context constraints"),
        ),
    },
    {
        "slug": "kv_cache",
        "zh": "KV Cache生命周期",
        "en": "KV-cache lifecycle management",
        "dimensions": (
            ("logical_ownership", "Session、Attempt与KV Slot逻辑归属", "logical ownership between sessions, attempts, and KV slots"),
            ("request_abort", "请求取消和推理引擎Abort路径", "request cancellation and inference-engine abort paths"),
            ("physical_reclaim", "CUDA VMM Slab物理显存回收", "physical HBM reclamation with CUDA VMM slabs"),
            ("prefix_cache", "Gateway前缀树和Worker缓存一致性", "consistency between gateway prefix trees and worker caches"),
            ("cache_transfer", "跨模型KV Cache迁移", "cross-model KV-cache transfer"),
            ("cache_observability", "缓存命中、释放延迟和显存观测", "cache hits, reclamation latency, and memory observability"),
        ),
    },
    {
        "slug": "mcp_tools",
        "zh": "MCP工具系统",
        "en": "MCP tool systems",
        "dimensions": (
            ("tool_discovery", "工具动态发现与Schema注册", "dynamic tool discovery and schema registration"),
            ("security_annotations", "只读、幂等与安全注解可信边界", "trust boundaries for read-only, idempotent, and safety annotations"),
            ("tool_concurrency", "工具并发、资源锁和冲突检测", "tool concurrency, resource locks, and conflict detection"),
            ("remote_lifecycle", "远程Server连接、超时和关闭", "remote server connection, timeout, and shutdown"),
            ("tool_protocol", "Function Call与MCP协议转换", "function-call and MCP protocol translation"),
            ("tool_testing", "工具选择率和长任务稳定性测试", "tool-selection and long-task stability testing"),
        ),
    },
    {
        "slug": "inference_gateway",
        "zh": "大模型推理Gateway",
        "en": "LLM inference gateways",
        "dimensions": (
            ("worker_discovery", "Worker注册、健康检查和故障剔除", "worker registration, health checks, and failure removal"),
            ("load_balancing", "Round-robin与Cache-aware负载均衡", "round-robin and cache-aware load balancing"),
            ("protocol_compat", "Chat Completions与Responses协议兼容", "Chat Completions and Responses compatibility"),
            ("stream_cancel", "SSE流式传输和断流取消", "SSE streaming and disconnect cancellation"),
            ("metrics", "吞吐、TTFT、ITL和排队指标", "throughput, TTFT, ITL, and queue metrics"),
            ("multi_replica", "多副本部署和亲和性路由", "multi-replica deployment and affinity routing"),
        ),
    },
    {
        "slug": "coding_agents",
        "zh": "代码Agent",
        "en": "coding agents",
        "dimensions": (
            ("repository_context", "仓库检索和上下文构建", "repository search and context construction"),
            ("patch_generation", "补丁生成和增量编辑", "patch generation and incremental editing"),
            ("test_validation", "测试执行和确定性验收", "test execution and deterministic acceptance"),
            ("sandbox_security", "Shell沙箱、权限和副作用控制", "shell sandboxing, permissions, and side-effect control"),
            ("failure_repair", "失败诊断和迭代修复", "failure diagnosis and iterative repair"),
            ("benchmarking", "SWE类Benchmark和回归评测", "SWE-style benchmarks and regression evaluation"),
        ),
    },
    {
        "slug": "rag_systems",
        "zh": "RAG系统",
        "en": "retrieval-augmented generation systems",
        "dimensions": (
            ("ingestion", "文档摄取、切分和元数据", "document ingestion, chunking, and metadata"),
            ("embedding", "Embedding模型和向量索引", "embedding models and vector indexes"),
            ("retrieval", "稀疏、稠密和混合检索", "sparse, dense, and hybrid retrieval"),
            ("reranking", "重排和上下文压缩", "reranking and context compression"),
            ("grounding", "引用、事实一致性和幻觉控制", "citations, factual consistency, and hallucination control"),
            ("evaluation", "召回率、答案质量和端到端评测", "recall, answer quality, and end-to-end evaluation"),
        ),
    },
    {
        "slug": "distributed_training",
        "zh": "分布式大模型训练",
        "en": "distributed LLM training",
        "dimensions": (
            ("data_parallel", "数据并行和梯度同步", "data parallelism and gradient synchronization"),
            ("model_parallel", "张量、流水线和专家并行", "tensor, pipeline, and expert parallelism"),
            ("memory", "激活、优化器和显存优化", "activation, optimizer, and memory optimization"),
            ("checkpoint", "分布式Checkpoint和恢复", "distributed checkpoints and recovery"),
            ("network", "通信拓扑和集合通信", "network topology and collective communication"),
            ("evaluation", "训练吞吐、扩展效率和稳定性", "training throughput, scaling efficiency, and stability"),
        ),
    },
)

METHODS = (
    ("official_docs", "基于官方文档和接口规范形成候选结论", "derive a candidate conclusion from official documentation and interface specifications"),
    ("source_audit", "基于官方源码和测试实现形成候选结论", "derive a candidate conclusion from official source code and tests"),
    ("paper_review", "基于论文方法与实验数据形成候选结论", "derive a candidate conclusion from papers and reported experiments"),
    ("reproduction", "通过最小复现实验形成候选结论", "derive a candidate conclusion through a minimal reproduction"),
    ("trace_analysis", "通过运行日志和执行Trace形成候选结论", "derive a candidate conclusion from runtime logs and execution traces"),
)

RESEARCH_CONSTRAINTS = (
    ("记录引用资料的版本和发布日期", "record source versions and publication dates"),
    ("至少比较两种实现方案及其取舍", "compare at least two implementation approaches and their trade-offs"),
    ("给出可复现的验证步骤", "provide reproducible validation steps"),
    ("列出关键指标和可证伪的验收条件", "state key metrics and falsifiable acceptance criteria"),
    ("区分官方声明、源码事实和分析推断", "separate official claims, source-code facts, and analytical inferences"),
    ("明确版本兼容边界和已知限制", "identify version-compatibility boundaries and known limitations"),
    ("说明失败场景和风险缓解方式", "describe failure scenarios and risk mitigations"),
    ("优先引用论文、官方文档和官方仓库", "prioritize papers, official documentation, and official repositories"),
    ("输出适用于工程决策的比较表", "produce a comparison table suitable for engineering decisions"),
    ("标注尚未通过实验验证的结论", "mark conclusions that have not been experimentally verified"),
    ("给出最小可行实验和扩展实验建议", "propose both a minimum viable experiment and a scaled experiment"),
    ("记录性能、成本与正确性之间的权衡", "record trade-offs among performance, cost, and correctness"),
)


@dataclass(frozen=True, slots=True)
class GeneratedSample:
    sample_id: str
    split: str
    topology_family: str
    language: str
    prompt: str
    latent_spec: dict[str, Any]
    plan: dict[str, Any]
    durations: dict[str, int]
    costs: dict[str, int]
    candidate_scores: dict[str, float]
    accepted: dict[str, bool]


def _slug(text: str) -> str:
    value = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return value or "subtask"


def _task_text(
    language: str,
    subject: str,
    topic: str,
    *,
    role: str = "research",
) -> str:
    if language == "zh":
        if role == "synthesis":
            return f"综合所有前置子任务关于{topic}的证据，比较关键差异、风险和适用边界，输出结构化最终报告。"
        if role == "scope":
            return f"界定{topic}的研究范围、术语、评价标准和证据要求，为后续子任务提供统一基线。"
        return f"独立调研{topic}中的{subject}；优先使用一手资料，明确事实、推断和未验证假设，输出可供最终汇总的结构化结论。"
    if role == "synthesis":
        return f"Synthesize all predecessor evidence about {topic}; compare key differences, risks, and applicability boundaries in a structured final report."
    if role == "scope":
        return f"Define the scope, terminology, evaluation criteria, and evidence requirements for {topic} as a common baseline for later subtasks."
    return f"Independently research {subject} in {topic}; prioritize primary sources, separate facts from inferences, and return structured findings for final synthesis."


def _render_prompt(
    rng: random.Random,
    language: str,
    topic: str,
    subjects: list[str],
    topology: str,
    method_count: int = 0,
) -> str:
    if language == "zh":
        joined = "、".join(subjects)
        if topology in {"race", "validated_race", "best_score", "quorum", "deadline"}:
            suffix = {
                "race": "请拆成相互独立的候选方案，任一方案完成即可结束。",
                "validated_race": "请拆成相互独立的候选方案，第一个通过验收的结果获胜。",
                "best_score": "请并行产生多个独立候选，并在全部完成后选择验收得分最高者。",
                "quorum": "请并行产生多个独立候选，在足够数量的候选通过并形成一致结论后结束。",
                "deadline": "请并行产生多个独立候选，并在时间截止时选择已通过验收的最佳结果。",
            }[topology]
            return f"围绕{topic}研究“{joined}”，采用{method_count}种不同证据路径。{suffix}"
        variants = (
            f"请系统调研{topic}，完整覆盖{joined}，将可并行方向交给不同子Agent，并在必要时汇总为统一报告。",
            f"围绕{topic}制作技术研究报告，重点包括{joined}。请识别并行关系与真实依赖，避免重复调研。",
            f"需要对{topic}开展多方向研究：{joined}。请生成可执行的子Agent DAG，并保证最终结论覆盖所有必要方向。",
        )
        return rng.choice(variants)
    joined = ", ".join(subjects)
    if topology in {"race", "validated_race", "best_score", "quorum", "deadline"}:
        suffix = {
            "race": "Create independent candidate approaches and finish when any candidate completes successfully.",
            "validated_race": "Create independent candidate approaches; the first result that passes acceptance wins.",
            "best_score": "Run independent candidates and select the highest accepted score after completion.",
            "quorum": "Run independent candidates and finish after enough accepted candidates agree.",
            "deadline": "Run independent candidates and select the best accepted result at the deadline.",
        }[topology]
        return f"Research {joined} for {topic} using {method_count} distinct evidence paths. {suffix}"
    variants = (
        f"Research {topic}, covering {joined}. Delegate independent directions to parallel child agents and synthesize all required evidence.",
        f"Prepare a technical report on {topic} with emphasis on {joined}. Identify true dependencies and avoid redundant research.",
        f"Build an executable child-agent DAG for a study of {topic}: {joined}. The final result must cover every required direction.",
    )
    return rng.choice(variants)


def _build_non_racing_plan(
    rng: random.Random,
    language: str,
    topic: str,
    dimensions: list[tuple[str, str]],
    topology: str,
) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    dimension_ids = [_slug(item[0]) for item in dimensions]
    if topology == "parallel_fan_in":
        for subtask_id, (_, subject) in zip(dimension_ids, dimensions):
            nodes.append({"id": subtask_id, "task": _task_text(language, subject, topic), "depends_on": []})
        nodes.append({"id": "final_report", "task": _task_text(language, "", topic, role="synthesis"), "depends_on": dimension_ids})
    elif topology == "chain":
        previous: list[str] = []
        for subtask_id, (_, subject) in zip(dimension_ids, dimensions):
            nodes.append({"id": subtask_id, "task": _task_text(language, subject, topic), "depends_on": previous})
            previous = [subtask_id]
        nodes.append({"id": "final_report", "task": _task_text(language, "", topic, role="synthesis"), "depends_on": previous})
    elif topology == "fork_join":
        nodes.append({"id": "research_scope", "task": _task_text(language, "", topic, role="scope"), "depends_on": []})
        for subtask_id, (_, subject) in zip(dimension_ids, dimensions):
            nodes.append({"id": subtask_id, "task": _task_text(language, subject, topic), "depends_on": ["research_scope"]})
        nodes.append({"id": "final_report", "task": _task_text(language, "", topic, role="synthesis"), "depends_on": dimension_ids})
    elif topology == "diamond":
        selected = dimensions[:2]
        selected_ids = dimension_ids[:2]
        nodes.append({"id": "research_scope", "task": _task_text(language, "", topic, role="scope"), "depends_on": []})
        for subtask_id, (_, subject) in zip(selected_ids, selected):
            nodes.append({"id": subtask_id, "task": _task_text(language, subject, topic), "depends_on": ["research_scope"]})
        nodes.append({"id": "final_report", "task": _task_text(language, "", topic, role="synthesis"), "depends_on": selected_ids})
    elif topology == "layered":
        first_count = max(2, len(dimensions) // 2)
        first_ids = dimension_ids[:first_count]
        second_ids = dimension_ids[first_count:]
        for subtask_id, (_, subject) in zip(first_ids, dimensions[:first_count]):
            nodes.append({"id": subtask_id, "task": _task_text(language, subject, topic), "depends_on": []})
        for index, (subtask_id, (_, subject)) in enumerate(zip(second_ids, dimensions[first_count:])):
            deps = [first_ids[index % len(first_ids)], first_ids[(index + 1) % len(first_ids)]]
            nodes.append({"id": subtask_id, "task": _task_text(language, subject, topic), "depends_on": sorted(set(deps))})
        sink_ids = second_ids or first_ids
        nodes.append({"id": "final_report", "task": _task_text(language, "", topic, role="synthesis"), "depends_on": sink_ids})
    elif topology == "mixed":
        terminal_candidates: set[str] = set(dimension_ids)
        for index, (subtask_id, (_, subject)) in enumerate(zip(dimension_ids, dimensions)):
            possible = dimension_ids[:index]
            dep_count = 0 if not possible else rng.randint(0, min(2, len(possible)))
            deps = sorted(rng.sample(possible, dep_count)) if dep_count else []
            for dep in deps:
                terminal_candidates.discard(dep)
            nodes.append({"id": subtask_id, "task": _task_text(language, subject, topic), "depends_on": deps})
        nodes.append({"id": "final_report", "task": _task_text(language, "", topic, role="synthesis"), "depends_on": sorted(terminal_candidates)})
    else:
        raise ValueError(f"unsupported non-racing topology: {topology}")
    return {
        "subtasks": nodes,
        "failure_policy": "fail_fast" if topology == "chain" and rng.random() < 0.5 else "continue",
        "join_policy": "all_terminal",
    }


def _build_racing_plan(
    rng: random.Random,
    language: str,
    topic: str,
    subject: str,
    topology: str,
) -> dict[str, Any]:
    method_count = rng.randint(3, 5)
    selected = rng.sample(list(METHODS), method_count)
    nodes = []
    for method_id, method_zh, method_en in selected:
        method = method_zh if language == "zh" else method_en
        if language == "zh":
            task = f"针对{topic}中的{subject}，{method}；本分支必须独立完成并输出结构化候选结论。"
        else:
            task = f"For {subject} in {topic}, {method}; complete this branch independently and return a structured candidate conclusion."
        nodes.append({"id": method_id, "task": task, "depends_on": []})
    join_policy = {
        "race": "any_completed_success",
        "validated_race": "any_accepted",
        "best_score": "best_score",
        "quorum": "quorum",
        "deadline": "deadline",
    }[topology]
    plan: dict[str, Any] = {
        "subtasks": nodes,
        "failure_policy": "continue",
        "join_policy": join_policy,
    }
    if topology != "race":
        plan["acceptance_policy"] = {
            "operator": "all",
            "validators": ["candidate-schema"],
            "minimum_score": round(rng.choice((0.55, 0.6, 0.65, 0.7)), 2),
        }
    if topology == "quorum":
        plan["quorum"] = rng.randint(2, min(3, method_count))
    if topology == "deadline":
        plan["deadline_seconds"] = float(rng.choice((15, 20, 30, 45)))
    return plan


def generate_sample(
    sample_index: int,
    split: str,
    topology: str,
    rng: random.Random,
) -> GeneratedSample:
    domain = rng.choice(DOMAIN_LIBRARY)
    language = "zh" if rng.random() < 0.72 else "en"
    topic = domain[language]
    available = list(domain["dimensions"])
    rng.shuffle(available)
    if topology == "diamond":
        dimension_count = 2
    elif topology == "fork_join":
        dimension_count = rng.randint(2, 5)
    else:
        dimension_count = rng.randint(3, 6)
    chosen = available[:dimension_count]
    dimensions = [(item[0], item[1] if language == "zh" else item[2]) for item in chosen]

    if topology in {"race", "validated_race", "best_score", "quorum", "deadline"}:
        subject = dimensions[0][1]
        plan = _build_racing_plan(rng, language, topic, subject, topology)
        prompt_subjects = [subject]
        method_count = len(plan["subtasks"])
    else:
        plan = _build_non_racing_plan(rng, language, topic, dimensions, topology)
        prompt_subjects = [item[1] for item in dimensions]
        method_count = 0

    parsed = parse_task_plan(plan)
    durations = {spec.id: rng.randint(2, 30) for spec in parsed.subtasks}
    costs = {spec.id: rng.randint(1, 8) for spec in parsed.subtasks}
    minimum_score = parsed.acceptance_policy.minimum_score
    candidate_scores = {spec.id: round(rng.uniform(0.4, 0.98), 4) for spec in parsed.subtasks}
    accepted = {subtask_id: score >= minimum_score for subtask_id, score in candidate_scores.items()}
    if parsed.join_policy in {"any_accepted", "best_score", "quorum", "deadline"}:
        required = parsed.quorum if parsed.join_policy == "quorum" else 1
        ranked = sorted(candidate_scores, key=candidate_scores.get, reverse=True)
        for subtask_id in ranked[:required]:
            candidate_scores[subtask_id] = max(candidate_scores[subtask_id], minimum_score + 0.05)
            accepted[subtask_id] = True
        if parsed.join_policy == "deadline":
            fastest = min(durations, key=durations.get)
            durations[fastest] = min(durations[fastest], int(parsed.deadline_seconds or 15) - 1)
            candidate_scores[fastest] = max(candidate_scores[fastest], minimum_score + 0.05)
            accepted[fastest] = True

    selected_constraints = rng.sample(list(RESEARCH_CONSTRAINTS), 2)
    constraints = [item[0] if language == "zh" else item[1] for item in selected_constraints]
    if language == "zh":
        constraint_sentence = "质量要求：" + "；".join(constraints) + "。"
    else:
        constraint_sentence = "Quality requirements: " + "; ".join(constraints) + "."
    prompt = _render_prompt(rng, language, topic, prompt_subjects, topology, method_count)
    prompt = prompt + " " + constraint_sentence
    for subtask in plan["subtasks"]:
        subtask["task"] = subtask["task"] + " " + constraint_sentence
    latent_spec = {
        "topic_slug": domain["slug"],
        "topic": topic,
        "dimensions": [{"id": item[0], "subject": item[1]} for item in dimensions],
        "topology_family": topology,
        "all_directions_required": parsed.join_policy == "all_terminal",
        "aggregation": parsed.join_policy,
        "quality_constraints": constraints,
    }
    return GeneratedSample(
        sample_id=f"graph-{sample_index:06d}",
        split=split,
        topology_family=topology,
        language=language,
        prompt=prompt,
        latent_spec=latent_spec,
        plan=plan,
        durations=durations,
        costs=costs,
        candidate_scores=candidate_scores,
        accepted=accepted,
    )


def solve_plan(
    plan_arguments: dict[str, Any],
    durations: dict[str, int],
    costs: dict[str, int],
    candidate_scores: dict[str, float] | None = None,
    accepted: dict[str, bool] | None = None,
) -> dict[str, Any]:
    plan: TaskPlan = parse_task_plan(plan_arguments)
    ids = [spec.id for spec in plan.subtasks]
    if set(durations) != set(ids) or set(costs) != set(ids):
        raise ValueError("duration and cost maps must exactly match plan nodes")
    candidates = candidate_scores or {subtask_id: 1.0 for subtask_id in ids}
    accepted_map = accepted or {subtask_id: True for subtask_id in ids}
    if set(candidates) != set(ids) or set(accepted_map) != set(ids):
        raise ValueError("candidate score and acceptance maps must exactly match plan nodes")

    incoming = {spec.id: len(spec.depends_on) for spec in plan.subtasks}
    dependents: dict[str, list[str]] = {spec.id: [] for spec in plan.subtasks}
    dependencies = {spec.id: list(spec.depends_on) for spec in plan.subtasks}
    for spec in plan.subtasks:
        for dependency in spec.depends_on:
            dependents[dependency].append(spec.id)
    ready = deque(sorted(subtask_id for subtask_id, count in incoming.items() if count == 0))
    layers: list[list[str]] = []
    topological_order: list[str] = []
    while ready:
        layer = list(ready)
        ready.clear()
        layers.append(layer)
        for current in layer:
            topological_order.append(current)
            for dependent in sorted(dependents[current]):
                incoming[dependent] -= 1
                if incoming[dependent] == 0:
                    ready.append(dependent)
    if len(topological_order) != len(ids):
        raise ValueError("plan is cyclic")

    finish_times: dict[str, float] = {}
    critical_parent: dict[str, str | None] = {}
    for subtask_id in topological_order:
        deps = dependencies[subtask_id]
        if deps:
            parent = max(deps, key=lambda item: (finish_times[item], item))
            start = finish_times[parent]
            critical_parent[subtask_id] = parent
        else:
            start = 0.0
            critical_parent[subtask_id] = None
        finish_times[subtask_id] = start + durations[subtask_id]

    serial_work = float(sum(durations.values()))
    winner: str | None = None
    join_policy = plan.join_policy
    if join_policy == "all_terminal":
        winner = max(ids, key=lambda item: (finish_times[item], item))
        join_time = finish_times[winner]
    elif join_policy == "any_completed_success":
        winner = min(ids, key=lambda item: (finish_times[item], item))
        join_time = finish_times[winner]
    elif join_policy == "any_accepted":
        eligible = [item for item in ids if accepted_map[item]]
        if not eligible:
            raise ValueError("any_accepted plan has no accepted candidate")
        winner = min(eligible, key=lambda item: (finish_times[item], item))
        join_time = finish_times[winner]
    elif join_policy == "best_score":
        eligible = [item for item in ids if accepted_map[item]]
        if not eligible:
            raise ValueError("best_score plan has no accepted candidate")
        winner = max(eligible, key=lambda item: (candidates[item], -finish_times[item], item))
        join_time = max(finish_times.values())
    elif join_policy == "quorum":
        eligible = sorted((finish_times[item], item) for item in ids if accepted_map[item])
        if len(eligible) < plan.quorum:
            raise ValueError("quorum plan has too few accepted candidates")
        join_time, winner = eligible[plan.quorum - 1]
    elif join_policy == "deadline":
        deadline = float(plan.deadline_seconds or 0)
        eligible = [item for item in ids if accepted_map[item] and finish_times[item] <= deadline]
        if not eligible:
            raise ValueError("deadline plan has no accepted candidate before deadline")
        winner = max(eligible, key=lambda item: (candidates[item], -finish_times[item], item))
        join_time = deadline
    else:
        raise ValueError(f"unsupported join policy: {join_policy}")

    critical_path: list[str] = []
    cursor = winner
    while cursor is not None:
        critical_path.append(cursor)
        cursor = critical_parent[cursor]
    critical_path.reverse()
    return {
        "topological_order": topological_order,
        "layers": layers,
        "edge_count": sum(len(value) for value in dependencies.values()),
        "critical_path": critical_path,
        "optimal_join_time": round(float(join_time), 4),
        "serial_work": round(serial_work, 4),
        "theoretical_speedup": round(serial_work / join_time, 4) if join_time else None,
        "total_cost": sum(costs.values()),
        "winner": winner,
        "join_policy": join_policy,
        "feasible": True,
    }


def validate_sample(sample: GeneratedSample) -> dict[str, Any]:
    plan = parse_task_plan(sample.plan)
    solution = solve_plan(
        sample.plan,
        sample.durations,
        sample.costs,
        sample.candidate_scores,
        sample.accepted,
    )
    if not sample.prompt.strip():
        raise ValueError("prompt is empty")
    if len(plan.subtasks) > 8:
        raise ValueError("plan exceeds runtime max_subtasks")
    if sample.topology_family in {"race", "validated_race", "best_score", "quorum", "deadline"}:
        if any(spec.depends_on for spec in plan.subtasks):
            raise ValueError("racing topology contains dependency edges")
    else:
        if plan.join_policy != "all_terminal":
            raise ValueError("dependency topology must use all_terminal")
        final = next((spec for spec in plan.subtasks if spec.id == "final_report"), None)
        if final is None or not final.depends_on:
            raise ValueError("dependency topology lacks a fan-in final_report")
    return solution


def iter_generated_samples(
    *,
    train_count: int,
    validation_count: int,
    test_count: int,
    seed: int,
) -> Iterable[GeneratedSample]:
    rng = random.Random(seed)
    index = 1
    seen_prompts: set[str] = set()
    seen_plans: set[str] = set()
    for split, count, topologies in (
        ("train", train_count, TRAIN_TOPOLOGIES),
        ("validation", validation_count, TRAIN_TOPOLOGIES),
        ("test_ood", test_count, OOD_TOPOLOGIES),
    ):
        schedule = [topologies[position % len(topologies)] for position in range(count)]
        rng.shuffle(schedule)
        for topology in schedule:
            while True:
                sample = generate_sample(index, split, topology, rng)
                plan_fingerprint = hashlib.sha256(
                    json.dumps(sample.plan, ensure_ascii=False, sort_keys=True).encode("utf-8")
                ).hexdigest()
                if sample.prompt not in seen_prompts and plan_fingerprint not in seen_plans:
                    break
            seen_prompts.add(sample.prompt)
            seen_plans.add(plan_fingerprint)
            yield sample
            index += 1


def canonical_record(sample: GeneratedSample, solution: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "sample_id": sample.sample_id,
        "split": sample.split,
        "topology_family": sample.topology_family,
        "language": sample.language,
        "prompt": sample.prompt,
        "latent_spec": sample.latent_spec,
        "plan": sample.plan,
        "node_attributes": {
            "durations": sample.durations,
            "costs": sample.costs,
            "candidate_scores": sample.candidate_scores,
            "accepted": sample.accepted,
        },
        "solution": solution,
    }


def sft_record(sample: GeneratedSample) -> dict[str, Any]:
    return {
        "instruction": "Generate the complete spawn_subtasks arguments for this request.",
        "input": sample.prompt,
        "output": json.dumps(sample.plan, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        "system": SYSTEM_PROMPT,
        "metadata": {
            "sample_id": sample.sample_id,
            "split": sample.split,
            "topology_family": sample.topology_family,
        },
    }


def dataset_statistics(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    records = list(records)
    topology = Counter(record["topology_family"] for record in records)
    splits = Counter(record["split"] for record in records)
    languages = Counter(record["language"] for record in records)
    node_counts = [len(record["plan"]["subtasks"]) for record in records]
    edge_counts = [record["solution"]["edge_count"] for record in records]
    speedups = [record["solution"]["theoretical_speedup"] for record in records]
    fingerprints = [
        hashlib.sha256(
            json.dumps(record["plan"], ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        for record in records
    ]
    return {
        "count": len(records),
        "splits": dict(sorted(splits.items())),
        "topology_families": dict(sorted(topology.items())),
        "languages": dict(sorted(languages.items())),
        "node_count": {"min": min(node_counts), "max": max(node_counts), "average": round(sum(node_counts) / len(node_counts), 4)},
        "edge_count": {"min": min(edge_counts), "max": max(edge_counts), "average": round(sum(edge_counts) / len(edge_counts), 4)},
        "theoretical_speedup": {"min": min(speedups), "max": max(speedups), "average": round(sum(speedups) / len(speedups), 4)},
        "unique_plan_fingerprints": len(set(fingerprints)),
        "all_feasible": all(record["solution"]["feasible"] for record in records),
    }
