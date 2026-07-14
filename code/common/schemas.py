from __future__ import annotations

import json
from typing import Any


VALID_ROLES = {"system", "user", "assistant", "tool"}
VALID_TASK_EXECUTION_STATUSES = {"pending", "running", "success", "error", "skipped"}

def make_ai_message(content: str = "", tool_calls: list[dict] | None = None) -> dict:
    message = {
        "role": "assistant",
        "content": content,
        "tool_calls": tool_calls or [],
    }
    validate_ai_message(message)
    return message


def make_tool_message(
    tool_call_id: str,
    name: str,
    content: str,
    status: str = "success",
) -> dict:
    if status not in {"success", "error"}:
        raise ValueError(f"invalid tool status: {status}")
    return {
        "role": "tool",
        "tool_call_id": tool_call_id,
        "name": name,
        "content": content,
        "status": status,
    }


def make_skill_result(
    skill_name: str,
    status: str,
    input_data: dict,
    output: dict | None = None,
    error: dict | None = None,
    latency_ms: float | None = None,
) -> dict:
    if status not in {"success", "error"}:
        raise ValueError(f"invalid skill status: {status}")
    return {
        "skill_name": skill_name,
        "status": status,
        "input": input_data,
        "output": output,
        "error": error,
        "latency_ms": latency_ms,
    }


def make_task_execution_result(
    task_id: str,
    task: str,
    status: str,
    input_data: dict,
    output: dict | None = None,
    error: dict | None = None,
    selected_tool: str | None = None,
    selected_model: str | None = None,
    executor_type: str | None = None,
    dependencies: list[str] | None = None,
    resources: dict | None = None,
    latency_ms: float | None = None,
) -> dict:
    if status not in {"success", "error", "skipped"}:
        raise ValueError(f"invalid task status: {status}")
    if not isinstance(input_data, dict):
        raise ValueError("task input_data must be a JSON object")
    return {
        "task_id": task_id,
        "task": task,
        "status": status,
        "input": input_data,
        "output": output,
        "error": error,
        "selected_tool": selected_tool,
        "selected_model": selected_model,
        "executor_type": executor_type,
        "dependencies": dependencies or [],
        "resources": resources,
        "latency_ms": latency_ms,
    }


def make_error_payload(exc: Exception) -> dict:
    # Stable error codes let B2/B3 handle failures without depending on exception text.
    message = str(exc)
    if isinstance(exc, FileNotFoundError):
        code = "FILE_NOT_FOUND"
    elif isinstance(exc, TimeoutError):
        code = "TIMEOUT"
    elif isinstance(exc, PermissionError):
        code = "PERMISSION_DENIED"
    elif isinstance(exc, ValueError):
        lowered = message.casefold()
        if "format" in lowered or "suffix" in lowered or "supports" in lowered:
            code = "UNSUPPORTED_FORMAT"
        elif "escapes data root" in lowered:
            code = "PATH_ESCAPE"
        else:
            code = "INVALID_ARGUMENT"
    else:
        code = "EXECUTION_ERROR"
    return {"type": type(exc).__name__, "code": code, "message": message}


def ensure_json_object(value: Any, label: str = "value") -> None:
    # Skill outputs are persisted and embedded in ToolMessage.content as JSON.
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    try:
        json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be JSON serializable") from exc


def normalize_tool_call(tool_call: dict[str, Any], index: int = 0) -> dict:
    if not isinstance(tool_call, dict):
        raise ValueError("tool call must be an object")
    if "function" in tool_call:
        function = tool_call.get("function") or {}
        name = function.get("name")
        args = function.get("arguments", {})
    else:
        name = tool_call.get("name")
        args = tool_call.get("args", {})
    if isinstance(args, str):
        import json

        args = json.loads(args)
    if not isinstance(name, str) or not name:
        raise ValueError("tool call name must be a non-empty string")
    if not isinstance(args, dict):
        raise ValueError("tool call args must be an object")
    call_id = tool_call.get("id") or f"call_{index + 1:03d}"
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("tool call id must be a non-empty string")
    return {"id": call_id, "name": name, "args": args}


def validate_ai_message(message: dict) -> None:
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise ValueError("AIMessage role must be assistant")
    if not isinstance(message.get("content"), str):
        raise ValueError("AIMessage content must be a string")
    tool_calls = message.get("tool_calls")
    if not isinstance(tool_calls, list):
        raise ValueError("AIMessage tool_calls must be a list")
    normalized = [normalize_tool_call(call, index) for index, call in enumerate(tool_calls)]
    message["tool_calls"] = normalized
    if not message["content"] and not normalized:
        raise ValueError("AIMessage must contain content or tool_calls")


def validate_messages(messages: Any) -> list[dict]:
    if not isinstance(messages, list):
        raise ValueError("messages must be a top-level array")
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise ValueError(f"message {index} must be an object")
        role = message.get("role")
        if role not in VALID_ROLES:
            raise ValueError(f"message {index} has invalid role: {role}")
        if not isinstance(message.get("content", ""), str):
            raise ValueError(f"message {index} content must be a string")
        if role == "assistant":
            message.setdefault("tool_calls", [])
            validate_ai_message(message)
        if role == "tool":
            for field in ("tool_call_id", "name", "status"):
                if field not in message:
                    raise ValueError(f"tool message {index} missing {field}")
    return messages


# 生成任务执行结果的函数
def make_task_execution_result(
    task_id: str,
    task: str,
    status: str,
    input_data: dict | None = None,
    output: dict | None = None,
    error: dict | None = None,
    selected_tool: str | None = None,
    selected_model: str | None = None,
    executor_type: str | None = None,
    dependencies: list[str] | None = None,
    resources: dict | None = None,
    latency_ms: float | None = None,
) -> dict:
    result = {
        "task_id": task_id,
        "task": task,
        "status": status,
        "input": input_data or {},
        "output": output,
        "error": error,
        "selected_tool": selected_tool,
        "selected_model": selected_model,
        "executor_type": executor_type,
        "dependencies": dependencies or [],
        "resources": resources or {},
        "latency_ms": latency_ms,
    }
    validate_task_execution_result(result)
    return result

# 验证任务执行结果的函数
def validate_task_execution_result(result: dict) -> None:
    if not isinstance(result, dict):
        raise ValueError("TaskExecutionResult must be an object")
    if not isinstance(result.get("task_id"), str) or not result["task_id"]:
        raise ValueError("TaskExecutionResult task_id must be a non-empty string")
    if not isinstance(result.get("task"), str) or not result["task"]:
        raise ValueError("TaskExecutionResult task must be a non-empty string")
    if result.get("status") not in VALID_TASK_EXECUTION_STATUSES:
        raise ValueError(f"invalid task execution status: {result.get('status')}")
    if not isinstance(result.get("input"), dict):
        raise ValueError("TaskExecutionResult input must be an object")
    if result.get("output") is not None:
        ensure_json_object(result["output"], "TaskExecutionResult output")
    if result.get("error") is not None:
        ensure_json_object(result["error"], "TaskExecutionResult error")
    dependencies = result.get("dependencies")
    if not isinstance(dependencies, list) or not all(isinstance(item, str) for item in dependencies):
        raise ValueError("TaskExecutionResult dependencies must be an array of strings")
    if not isinstance(result.get("resources"), dict):
        raise ValueError("TaskExecutionResult resources must be an object")
    for optional_string in ("selected_tool", "selected_model", "executor_type"):
        value = result.get(optional_string)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"TaskExecutionResult {optional_string} must be a string or null")
