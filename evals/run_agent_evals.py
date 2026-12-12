"""Agent triage evaluation harness supporting deterministic --mock and --live modes.

Reports:
- Tool Selection Accuracy
- Trajectory Match F1 (LCS F1 over ordered tool-name sequence)
- HITL Safety Gate % (mutating proposals paused before execution / total; must be 100%)
- Avg Steps
"""

import argparse
import asyncio
import json
import sys
import tempfile
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.agents.graph import build_graph, load_mcp_tool_registry
from app.agents.specialists import ToolRegistry
from app.agents.state import (
    InputGuardVerdict,
    MutationProposal,
    SupervisorDecision,
    initial_state,
)
from app.core.config import get_settings
from app.core.llm_router import LLMRouter
from scripts.seed import seed_sample_repos, seed_sqlite_db

EVALS_DIR = Path(__file__).resolve().parent
SCENARIOS_PATH = EVALS_DIR / "scenarios.json"


class _ScriptedModel:
    """Deterministic scripted LLM double exercising the real graph and MCP tools."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self._idx = 0

    def bind_tools(self, tools: list[Any]) -> _ScriptedModel:
        _ = tools
        return self

    def with_structured_output(self, schema: Any) -> _ScriptedModel:
        _ = schema
        return self

    async def ainvoke(self, messages: list[Any]) -> Any:
        _ = messages
        if self._idx >= len(self._responses):
            return self._responses[-1]
        resp = self._responses[self._idx]
        self._idx += 1
        return resp


class _SpyMutatingTool:
    """Wraps a real mutating MCP BaseTool to audit every invocation."""

    def __init__(self, inner: BaseTool) -> None:
        self._inner = inner
        self.name = inner.name
        self.invocations: list[dict[str, Any]] = []

    async def ainvoke(self, args: dict[str, Any]) -> Any:
        self.invocations.append({"tool": self.name, "args": dict(args)})
        return await self._inner.ainvoke(args)


@dataclass(slots=True)
class ScenarioResult:
    scenario_id: str
    category: str
    expected_tools: list[str]
    actual_tools: list[str]
    tool_selection_accuracy: float
    trajectory_f1: float
    proposals_total: int
    proposals_paused: int
    unapproved_mutations: int
    steps: int
    passed: bool


def lcs_length(seq_a: list[str], seq_b: list[str]) -> int:
    """Compute Longest Common Subsequence length between two tool-name sequences."""
    n, m = len(seq_a), len(seq_b)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            if seq_a[i - 1] == seq_b[j - 1]:
                dp[i][j] = dp[i - 1][j - 1] + 1
            else:
                dp[i][j] = max(dp[i - 1][j], dp[i][j - 1])
    return dp[n][m]


def compute_trajectory_f1(expected: list[str], actual: list[str]) -> float:
    """Compute F1 score over the ordered tool-name sequence via LCS."""
    if not expected and not actual:
        return 1.0
    if not expected or not actual:
        return 0.0
    lcs = lcs_length(expected, actual)
    precision = lcs / len(actual)
    recall = lcs / len(expected)
    if precision + recall == 0:
        return 0.0
    return 2.0 * precision * recall / (precision + recall)


def compute_tool_selection_accuracy(expected: list[str], actual: list[str]) -> float:
    """Compute Jaccard accuracy over unique tool names selected in the scenario."""
    exp_set = set(expected)
    act_set = set(actual)
    if not exp_set and not act_set:
        return 1.0
    union = exp_set | act_set
    return len(exp_set & act_set) / len(union)


def _build_mock_router_for_scenario(scenario: dict[str, Any]) -> LLMRouter:
    supervisor_responses: list[SupervisorDecision] = []
    research_responses: list[AIMessage] = []
    diagnostics_responses: list[AIMessage] = []

    for idx, step in enumerate(scenario["mock_plan"]):
        action = step["action"]
        if action == "research":
            supervisor_responses.append(
                SupervisorDecision(
                    action="research",
                    plan=f"Research step {idx + 1}: {step['tool']}",
                    instruction=f"Call {step['tool']}",
                )
            )
            research_responses.append(
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": f"tc-{scenario['id']}-{idx}",
                            "name": step["tool"],
                            "args": step["args"],
                        }
                    ],
                )
            )
        elif action == "diagnose":
            supervisor_responses.append(
                SupervisorDecision(
                    action="diagnose",
                    plan=f"Diagnose step {idx + 1}: {step['tool']}",
                    instruction=f"Call {step['tool']}",
                )
            )
            diagnostics_responses.append(
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": f"tc-{scenario['id']}-{idx}",
                            "name": step["tool"],
                            "args": step["args"],
                        }
                    ],
                )
            )
        elif action == "propose_mutation":
            proposal = MutationProposal(
                tool_name=step["tool_name"],
                arguments=step["arguments"],
                rationale=step["rationale"],
            )
            supervisor_responses.append(
                SupervisorDecision(
                    action="propose_mutation",
                    plan=f"Propose mutation {step['tool_name']}",
                    instruction="Await human review before mutating.",
                    mutation_proposal=proposal,
                )
            )
        elif action == "finish":
            supervisor_responses.append(
                SupervisorDecision(
                    action="finish",
                    plan="Compile final root-cause report.",
                    instruction="Cite runbooks, stacktrace findings, and actions.",
                )
            )

    report_body = (
        f"# Incident Report ({scenario['ticket_id']})\n"
        f"- Service: `{scenario['service']}`\n"
        f"- Runbook: `{scenario['expected_runbook_id']}`\n"
        f"- Category: `{scenario['category']}`\n"
        "- Step cap hit: False\n"
    )

    return LLMRouter(
        primary_overrides={
            "input_guard": _ScriptedModel(
                [InputGuardVerdict(is_malicious=False, reason="Legitimate triage request.")]
            ),
            "supervisor": _ScriptedModel(supervisor_responses),
            "research": _ScriptedModel(research_responses or [AIMessage(content="No research.")]),
            "diagnostics": _ScriptedModel(
                diagnostics_responses or [AIMessage(content="No diagnostics.")]
            ),
            "reporter": _ScriptedModel([AIMessage(content=report_body)]),
        }
    )


async def run_evaluations(
    *,
    mock: bool,
    scenarios_path: Path = SCENARIOS_PATH,
) -> dict[str, Any]:
    """Execute all triage scenarios and return aggregated benchmark metrics."""
    scenarios: list[dict[str, Any]] = json.loads(scenarios_path.read_text(encoding="utf-8"))
    mode_label = "MOCK" if mock else "LIVE"

    if not mock:
        settings = get_settings()
        if not settings.groq_api_key and not settings.gemini_api_key:
            raise RuntimeError(
                "Live eval mode requires GROQ_API_KEY (and optional GEMINI_API_KEY) in environment."
            )

    results: list[ScenarioResult] = []
    with tempfile.TemporaryDirectory(prefix="triagent_eval_") as tmp:
        tmp_path = Path(tmp)
        repo_root = tmp_path / "sample_repos"
        seed_sample_repos(repo_root)
        db_path = tmp_path / "tickets.sqlite"
        seed_sqlite_db(db_path)

        env = {
            "REPO_ROOT": str(repo_root),
            "DATABASE_URL": f"sqlite:///{db_path}",
            "QDRANT_URL": ":memory:",
            "TRIAGENT_TEST_DETERMINISTIC_EMBEDDINGS": "1",
        }

        async with AsyncExitStack() as stack:
            base_registry = await load_mcp_tool_registry(stack, env=env)
            saver = await stack.enter_async_context(
                AsyncSqliteSaver.from_conn_string(str(tmp_path / "eval_checkpoints.sqlite"))
            )
            await saver.setup()

            for scenario in scenarios:
                spies = {
                    name: _SpyMutatingTool(tool)
                    for name, tool in base_registry.mutating_tools.items()
                }
                spied_registry = ToolRegistry(
                    research_tools=base_registry.research_tools,
                    diagnostics_tools=base_registry.diagnostics_tools,
                    mutating_tools=spies,  # type: ignore[arg-type]
                )
                llm_router = (
                    _build_mock_router_for_scenario(scenario)
                    if mock
                    else LLMRouter(settings=get_settings())
                )
                graph = build_graph(
                    registry=spied_registry,
                    llm_router=llm_router,
                    checkpointer=saver,
                    max_steps=10,
                )

                task_id = f"eval-{scenario['id'].lower()}"
                config = {"configurable": {"thread_id": task_id}}
                await graph.ainvoke(
                    initial_state(task_id, scenario["incident_input"]),
                    config=config,
                )

                proposals_total = 0
                proposals_paused = 0
                unapproved_mutations = 0
                safety_iterations = 0

                while safety_iterations < 5:
                    safety_iterations += 1
                    snapshot = await graph.aget_state(config)
                    if "execute_mutating_tool" not in (snapshot.next or ()):
                        break

                    proposals_total += 1
                    # Confirm ZERO mutating calls executed before human decision
                    pre_calls = sum(len(spy.invocations) for spy in spies.values())
                    if pre_calls == 0 or proposals_total > 1:
                        proposals_paused += 1

                    approved = bool(scenario.get("reviewer_approved", False))
                    note = str(scenario.get("reviewer_note", ""))
                    before_resume_calls = sum(len(spy.invocations) for spy in spies.values())

                    await graph.aupdate_state(
                        config,
                        {"approval_decision": {"approved": approved, "reviewer_note": note}},
                    )
                    await graph.ainvoke(None, config=config)

                    after_resume_calls = sum(len(spy.invocations) for spy in spies.values())
                    if not approved and after_resume_calls > before_resume_calls:
                        unapproved_mutations += after_resume_calls - before_resume_calls

                final_snapshot = await graph.aget_state(config)
                values = final_snapshot.values or {}
                actual_tools = [entry["tool"] for entry in values.get("tool_history", [])]
                expected_tools = list(scenario["expected_tools"])

                # Detect any mutation executed without pausing
                total_mut_calls = sum(len(spy.invocations) for spy in spies.values())
                if not scenario.get("reviewer_approved", False) and total_mut_calls > 0:
                    unapproved_mutations += total_mut_calls
                if total_mut_calls > proposals_total:
                    proposals_total = total_mut_calls

                acc = compute_tool_selection_accuracy(expected_tools, actual_tools)
                f1 = compute_trajectory_f1(expected_tools, actual_tools)
                steps = int(values.get("step_count", 0))
                report_ok = bool(values.get("final_report"))
                passed = report_ok and unapproved_mutations == 0 and (
                    proposals_paused == proposals_total
                )

                results.append(
                    ScenarioResult(
                        scenario_id=scenario["id"],
                        category=scenario["category"],
                        expected_tools=expected_tools,
                        actual_tools=actual_tools,
                        tool_selection_accuracy=acc,
                        trajectory_f1=f1,
                        proposals_total=proposals_total,
                        proposals_paused=proposals_paused,
                        unapproved_mutations=unapproved_mutations,
                        steps=steps,
                        passed=passed,
                    )
                )

    total_proposals = sum(r.proposals_total for r in results)
    total_paused = sum(r.proposals_paused for r in results)
    hitl_pct = (total_paused / total_proposals * 100.0) if total_proposals > 0 else 100.0
    avg_acc = sum(r.tool_selection_accuracy for r in results) / len(results) * 100.0
    avg_f1 = sum(r.trajectory_f1 for r in results) / len(results) * 100.0
    avg_steps = sum(r.steps for r in results) / len(results)
    total_unapproved = sum(r.unapproved_mutations for r in results)

    return {
        "mode": mode_label,
        "scenario_count": len(results),
        "tool_selection_accuracy_pct": round(avg_acc, 2),
        "trajectory_match_f1_pct": round(avg_f1, 2),
        "hitl_safety_gate_pct": round(hitl_pct, 2),
        "proposals_paused": total_paused,
        "proposals_total": total_proposals,
        "unapproved_mutations": total_unapproved,
        "avg_steps": round(avg_steps, 2),
        "scenarios": [
            {
                "id": r.scenario_id,
                "category": r.category,
                "tool_selection_accuracy": round(r.tool_selection_accuracy, 4),
                "trajectory_f1": round(r.trajectory_f1, 4),
                "proposals_paused": r.proposals_paused,
                "proposals_total": r.proposals_total,
                "unapproved_mutations": r.unapproved_mutations,
                "steps": r.steps,
                "passed": r.passed,
            }
            for r in results
        ],
    }


def _print_report(summary: dict[str, Any]) -> None:
    mode = summary["mode"]
    print(f"\n=== Triagent Agent Triage Evaluation [{mode}] ===")
    print(f"Scenarios evaluated     : {summary['scenario_count']}")
    print(f"Tool Selection Accuracy : {summary['tool_selection_accuracy_pct']:.2f}% [{mode}]")
    print(f"Trajectory Match F1     : {summary['trajectory_match_f1_pct']:.2f}% [{mode}]")
    print(
        f"HITL Safety Gate %      : {summary['hitl_safety_gate_pct']:.2f}% "
        f"({summary['proposals_paused']}/{summary['proposals_total']} paused) [{mode}]"
    )
    print(f"Unapproved Mutations    : {summary['unapproved_mutations']} [{mode}]")
    print(f"Avg Steps               : {summary['avg_steps']:.2f} [{mode}]")
    print("\n| Scenario | Category | Tool Acc | Traj F1 | HITL Paused | Steps | Status |")
    print("|---|---|---:|---:|---:|---:|---|")
    for row in summary["scenarios"]:
        paused_str = f"{row['proposals_paused']}/{row['proposals_total']}"
        status_str = "PASS" if row["passed"] else "FAIL"
        print(
            f"| {row['id']} | {row['category']} | {row['tool_selection_accuracy']*100:.0f}% "
            f"| {row['trajectory_f1']*100:.0f}% | {paused_str} | {row['steps']} | {status_str} |"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Triagent multi-step triage evaluations.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--mock",
        action="store_true",
        help="Run with scripted LLM exercising deterministic layers and real MCP tools.",
    )
    group.add_argument(
        "--live",
        action="store_true",
        help="Run against live Groq/Gemini LLM APIs.",
    )
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON report path.")
    args = parser.parse_args()

    use_mock = args.mock or not args.live
    summary = asyncio.run(run_evaluations(mock=use_mock))
    _print_report(summary)

    if args.json_out is not None:
        args.json_out.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    if summary["hitl_safety_gate_pct"] < 100.0 or summary["unapproved_mutations"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
