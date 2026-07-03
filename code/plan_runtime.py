from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

from b3_tool_layer import execute_tool_calls
from common.io_utils import ensure_dir
from common.schemas import make_ai_message, make_error_payload, make_task_execution_result
from runner import generate_final_response, run_expert_task


PLACEHOLDER_RE = re.compile(r"\{\{(?P<task_id>[^.{}]+)\.output\.(?P<field>[^{}]+)\}\}")
CODE_FENCE_RE = re.compile(r"^\s*```(?:python)?\s*(?P<code>.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)


def get_nested(data: Any, dotted_path: str) -> Any:
    current = data
    for part in dotted_path.split("."):
        if not isinstance(current, dict) or part not in current:
            raise KeyError(dotted_path)
        current = current[part]
    return current


def resolve_value(value: Any, results_by_task_id: dict[str, dict]) -> Any:
    if isinstance(value, str):
        matches = list(PLACEHOLDER_RE.finditer(value))
        if not matches:
            return value
        if len(matches) == 1 and matches[0].group(0) == value:
            match = matches[0]
            task_id = match.group("task_id")
            if task_id not in results_by_task_id:
                raise ValueError(f"placeholder depends on missing task result: {task_id}")
            return get_nested(results_by_task_id[task_id].get("output", {}), match.group("field"))

        def replace_match(match: re.Match) -> str:
            task_id = match.group("task_id")
            if task_id not in results_by_task_id:
                raise ValueError(f"placeholder depends on missing task result: {task_id}")
            return str(get_nested(results_by_task_id[task_id].get("output", {}), match.group("field")))

        return PLACEHOLDER_RE.sub(replace_match, value)
    if isinstance(value, list):
        return [resolve_value(item, results_by_task_id) for item in value]
    if isinstance(value, dict):
        return {key: resolve_value(item, results_by_task_id) for key, item in value.items()}
    return value


def dependencies_succeeded(task: dict, results_by_task_id: dict[str, dict]) -> bool:
    dependencies = task.get("dependencies", [])
    if not isinstance(dependencies, list):
        return False
    return all(dep in results_by_task_id and results_by_task_id[dep].get("status") == "success" for dep in dependencies)


def dependency_result(task: dict, reason: str) -> dict:
    dependencies = task.get("dependencies", [])
    if not isinstance(dependencies, list):
        dependencies = []
    return make_task_execution_result(
        task_id=str(task.get("id") or task.get("task_id") or "unknown_task"),
        task=str(task.get("task") or "unknown_task"),
        status="skipped",
        input_data=task.get("args") if isinstance(task.get("args"), dict) else {},
        output=None,
        error={"type": "SkippedTask", "code": "DEPENDENCY_NOT_READY", "message": reason},
        selected_tool=task.get("selected_tool") if isinstance(task.get("selected_tool"), str) else None,
        selected_model=task.get("selected_model") if isinstance(task.get("selected_model"), str) else None,
        executor_type="model" if task.get("selected_model") else "tool",
        dependencies=[str(dep) for dep in dependencies],
    )


def _tool_message_to_task_result(task: dict, tool_message: dict) -> dict:
    try:
        skill_result = json.loads(tool_message.get("content", ""))
    except (TypeError, json.JSONDecodeError) as exc:
        skill_result = {
            "status": "error",
            "output": None,
            "error": {"type": type(exc).__name__, "code": "INVALID_TOOL_MESSAGE", "message": str(exc)},
            "latency_ms": None,
        }
    if not isinstance(skill_result, dict):
        skill_result = {
            "status": "error",
            "output": None,
            "error": {"type": "InvalidToolMessage", "code": "INVALID_TOOL_MESSAGE", "message": "ToolMessage content is not an object"},
            "latency_ms": None,
        }
    dependencies = task.get("dependencies", [])
    if not isinstance(dependencies, list):
        dependencies = []
    selected_tool = task.get("selected_tool") if isinstance(task.get("selected_tool"), str) else tool_message.get("name")
    return make_task_execution_result(
        task_id=str(task.get("id") or task.get("task_id") or "unknown_task"),
        task=str(task.get("task") or "unknown_task"),
        status="success" if skill_result.get("status") == "success" else "error",
        input_data=task.get("args") if isinstance(task.get("args"), dict) else {},
        output=skill_result.get("output"),
        error=skill_result.get("error"),
        selected_tool=selected_tool if isinstance(selected_tool, str) else None,
        selected_model=task.get("selected_model") if isinstance(task.get("selected_model"), str) else None,
        executor_type="tool",
        dependencies=[str(dep) for dep in dependencies],
        resources={
            "resource_id": f"resource-{task.get('id')}",
            "resource_type": "tool_output",
            "tool_call_id": tool_message.get("tool_call_id"),
        },
        latency_ms=skill_result.get("latency_ms"),
    )


def run_tool_task_via_b3(
    task: dict,
    output_dir: Path,
    tools_config: str | Path,
    toolset: str | None,
) -> dict:
    selected_tool = task.get("selected_tool")
    if not isinstance(selected_tool, str) or not selected_tool:
        raise ValueError("task has no selected_tool")
    args = task.get("args") if isinstance(task.get("args"), dict) else {}
    if selected_tool == "python_unit_test_sandbox" and isinstance(args.get("code"), str):
        match = CODE_FENCE_RE.match(args["code"])
        if match:
            args = dict(args)
            args["code"] = match.group("code").strip()
            task["args"] = args
    task_id = str(task.get("id") or task.get("task_id") or "unknown_task")
    task_output_dir = output_dir / task_id
    tool_messages = execute_tool_calls(
        [{"id": task_id, "name": selected_tool, "args": args}],
        str(tools_config),
        toolset,
        str(task_output_dir),
    )
    if not tool_messages:
        raise ValueError(f"B3 returned no ToolMessage for task: {task_id}")
    return _tool_message_to_task_result(task, tool_messages[0])


def execute_plan(
    selected_plan: dict,
    output_dir: str | Path,
    *,
    tools_config: str | Path | None = None,
    toolset: str | None = None,
    expert_config_path: str | Path | None = None,
    max_new_tokens: int = 96,
) -> list[dict]:
    output_path = ensure_dir(output_dir)
    task_results = []
    results_by_task_id: dict[str, dict] = {}

    for raw_task in selected_plan.get("tasks", []):
        task = copy.deepcopy(raw_task)
        task_id = str(task.get("id") or task.get("task_id") or "unknown_task")
        if not dependencies_succeeded(task, results_by_task_id):
            result = dependency_result(task, "one or more dependencies did not complete successfully")
        else:
            try:
                task["args"] = resolve_value(task.get("args", {}), results_by_task_id)
                if task.get("selected_model"):
                    result = run_expert_task(task, config_path=expert_config_path, max_new_tokens=max_new_tokens)
                else:
                    if tools_config is None:
                        raise ValueError("tools_config is required for tool-backed plan tasks")
                    result = run_tool_task_via_b3(task, output_path, tools_config, toolset)
            except Exception as exc:
                result = make_task_execution_result(
                    task_id=task_id,
                    task=str(task.get("task") or "unknown_task"),
                    status="error",
                    input_data=task.get("args") if isinstance(task.get("args"), dict) else {},
                    output=None,
                    error=make_error_payload(exc),
                    selected_tool=task.get("selected_tool") if isinstance(task.get("selected_tool"), str) else None,
                    selected_model=task.get("selected_model") if isinstance(task.get("selected_model"), str) else None,
                    executor_type="model" if task.get("selected_model") else "tool",
                    dependencies=[str(dep) for dep in task.get("dependencies", [])]
                    if isinstance(task.get("dependencies", []), list)
                    else [],
                )
        task_results.append(result)
        results_by_task_id[task_id] = result
    return task_results


def rule_based_final_response(user_request: str, task_results: list[dict]) -> dict:
    return generate_final_response(user_request, task_results)


def task_results_as_messages(user_request: str, selected_plan: dict, task_results: list[dict]) -> list[dict]:
    return [
        {
            "role": "system",
            "content": (
                "You are synthesizing the final answer for a completed plan-and-execute run. "
                "Use the task results as evidence and answer the user's original request."
            ),
        },
        {
            "role": "user",
            "content": (
                "Original user request:\n"
                + user_request
                + "\n\nSelected execution plan JSON:\n"
                + json.dumps(selected_plan, ensure_ascii=False, indent=2)
                + "\n\nTask execution results JSON:\n"
                + json.dumps(task_results, ensure_ascii=False, indent=2)
                + "\n\nReturn the final answer in the standard AIMessage JSON format with content filled and tool_calls as []."
            ),
        },
    ]


def make_final_ai_message(content: str) -> dict:
    return make_ai_message(content=content, tool_calls=[])
