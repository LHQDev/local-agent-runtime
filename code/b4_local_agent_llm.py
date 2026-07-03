from __future__ import annotations

import argparse
import json
import re
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any


from common.io_utils import append_jsonl, read_json, read_yaml, write_json
from common.logging_utils import now_iso
from common.path_utils import resolve_cli_path, resolve_from_file
from common.schemas import make_ai_message, validate_ai_message, validate_messages
from plan_runtime import execute_plan, rule_based_final_response, task_results_as_messages


PARSE_ERROR_CONTENT = "模型输出解析失败，无法生成有效工具调用或最终回答。"
_MODEL_CACHE: dict[tuple[str, ...], tuple[Any, Any]] = {}
SCHEMA_PASSING_MODES = {"prompt_injection", "native_tools"}

# 加载模型配置(yaml配置)
def _load_model_config(model_config: str | Path) -> tuple[Path, dict]:
    path = Path(model_config).resolve()
    config = read_yaml(path)
    if not isinstance(config, dict):
        raise ValueError("model.yaml must contain an object")
    return path, config

# 路径拼接函数
def _artifact_paths(artifact_dir: str | Path, stem: str | None) -> tuple[Path, Path, Path]:
    directory = Path(artifact_dir)
    prefix = f"{stem}_" if stem else ""
    return (
        directory / f"{prefix}raw_model_output.json",
        directory / f"{prefix}ai_message.json",
        directory / "llm_run_log.jsonl",
    )

# 路径拼接函数：plan.json
def _plan_artifact_path(artifact_dir: str | Path, stem: str | None) -> Path:
    directory = Path(artifact_dir)
    prefix = f"{stem}_" if stem else ""
    return directory / f"{prefix}plan.json"

# 生成工具 schema 校验报告文件的完整路径
def _schema_passing_artifact_path(artifact_dir: str | Path, stem: str | None) -> Path:
    directory = Path(artifact_dir)
    prefix = f"{stem}_" if stem else ""
    return directory / f"{prefix}schema_passing_report.json"

# 获取工具名称列表
def _tool_names_from_schema(tools_schema: list[dict]) -> list[str]:
    names = []
    for item in tools_schema:
        if isinstance(item, dict):
            function = item.get("function")
            if isinstance(function, dict) and isinstance(function.get("name"), str):
                names.append(function["name"])
    return names

# 计算工具 schema 的 JSON 字符串长度（字符数）
def _schema_text_chars(tools_schema: list[dict]) -> int:
    return len(json.dumps(tools_schema, ensure_ascii=False))


def _safe_id(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip())
    return safe.strip("._") or "item"

# 获取工具的结果（字典中的content数据）
def _extract_tool_result(message: dict) -> dict:
    try:
        result = json.loads(message["content"])
    except (KeyError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError("ToolMessage content is not a SkillResult JSON string") from exc
    if not isinstance(result, dict):
        raise ValueError("ToolMessage content must decode to an object")
    return result

# 拓展一 添加：获取最后用户输入的消息
def _latest_user_text(messages: list[dict]) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            return message.get("content", "")
    return ""

# 拓展一 添加：文本格式化 + 超长截断缩略
def _shorten_text(text: str, max_chars: int = 180) -> str:
    normalized = re.sub(r"\s+", " ", text).strip()
    if len(normalized) <= max_chars:
        return normalized
    return normalized[: max_chars - 3] + "..."

# 拓展一 添加：工具调用的 id 不能重复
def _ensure_unique_tool_call_ids(tool_calls: list[dict]) -> None:
    ids = [call.get("id") for call in tool_calls]
    if len(ids) != len(set(ids)):
        raise ValueError("tool call ids must be unique within one AIMessage")

# 生成工具调用列表
def _mock_tool_calls_for_request(user_text: str) -> list[dict]:
    lower_text = user_text.lower()
    tool_calls = []
    if any(keyword in user_text for keyword in ("读取", "文件", "文档", "docs")) or "read" in lower_text:
        tool_calls.append(
            {
                "id": "call_001",
                "name": "file_reader",
                "args": {"path": "docs/agent_intro.txt", "max_chars": 2000},
            }
        )
    if any(keyword in user_text for keyword in ("计算", "算", "表达式")) or "calculate" in lower_text:
        tool_calls.append(
            {
                "id": f"call_{len(tool_calls) + 1:03d}",
                "name": "calculator",
                "args": {"expression": "23 * 17 + 9"},
            }
        )
    if not tool_calls:
        tool_calls.append(
            {
                "id": "call_001",
                "name": "file_reader",
                "args": {"path": "docs/agent_intro.txt", "max_chars": 2000},
            }
        )
    return tool_calls

# 接收一轮工具执行后的返回消息列表，自动区分工具成功结果 / 工具执行报错
def _mock_answer_from_tool_messages(tool_messages: list[dict]) -> dict:
    summaries = []
    errors = []
    for message in tool_messages:
        result = _extract_tool_result(message)
        tool_name = message.get("name", result.get("skill_name", "unknown"))
        if message.get("status") != "success" or result.get("status") != "success":
            error = result.get("error") or {}
            detail = error.get("message") if isinstance(error, dict) else str(error)
            errors.append(f"{tool_name}: {detail or 'unknown tool error'}")
            continue

        output = result.get("output") or {}
        if tool_name == "file_reader" and isinstance(output, dict):
            content = output.get("content", "")
            summaries.append(f"file_reader returned: {_shorten_text(str(content))}")
        elif tool_name == "calculator" and isinstance(output, dict):
            summaries.append(f"calculator result: {output.get('result')}")
        else:
            summaries.append(f"{tool_name} returned: {_shorten_text(json.dumps(output, ensure_ascii=False))}")

    if errors:
        return make_ai_message("Some tool calls failed:\n" + "\n".join(f"- {item}" for item in errors), [])
    if not summaries:
        return make_ai_message("No usable tool result was provided.", [])
    return make_ai_message("Combined tool results:\n" + "\n".join(f"{index}. {item}" for index, item in enumerate(summaries, 1)), [])


def _mock_generate(messages: list[dict]) -> dict:
    tool_messages = [message for message in messages if message.get("role") == "tool"]
    if tool_messages:
        return _mock_answer_from_tool_messages(tool_messages)
    return make_ai_message("", _mock_tool_calls_for_request(_latest_user_text(messages)))

# 根据工具名称映射到任务名称
def _task_name_from_tool(tool_name: str) -> str:
    mapping = {
        "calculator": "calculate_expression",
        "file_reader": "read_local_file",
        "local_file_search": "search_local_files",
        "table_analyzer": "analyze_table",
        "format_converter": "convert_format",
        "read_then_convert": "read_and_convert_file",
        "python_sandbox": "run_python_snippet",
        "python_unit_test_sandbox": "run_python_unit_tests",
        "web_search": "search_web",
    }
    return mapping.get(tool_name, f"use_{tool_name}")

# 生成计划的模拟函数
def _mock_generate_plan(messages: list[dict], tools_schema: list[dict]) -> dict:
    user_text = _latest_user_text(messages)
    tool_calls = _mock_tool_calls_for_request(user_text)
    steps = []
    tasks = []
    for index, call in enumerate(tool_calls, 1):
        if call["name"] == "file_reader":
            objective = "Read the requested local document with file_reader."
        elif call["name"] == "calculator":
            objective = "Calculate the requested arithmetic expression with calculator."
        else:
            objective = f"Use {call['name']} for the matching part of the task."
        steps.append(objective)
        tasks.append(
            {
                "id": f"task_{index:03d}",
                "task": _task_name_from_tool(call["name"]),
                "args": call.get("args", {}),
                "dependencies": [],
                "task_tools": [call["name"]],
            }
        )
    steps.append("Combine all tool results into one final answer.")
    return {
        "steps": steps,
        "tasks": tasks,
        "tool_names": [call["name"] for call in tool_calls],
        "summary": "Plan independent tasks first; model selection and execution happen in later stages.",
        "source": "mock",
        "available_tool_count": len(tools_schema),
    }

#  JSON 修复函数
#  1. 包含文字等其他字符
#  2. 多层转义引号 \"tool_calls\" ..
def _parse_tool_calls_fragment(raw_text: str, original_error: json.JSONDecodeError) -> dict:
    markers = ['"tool_calls":[', '\\"tool_calls\\":[']
    marker_index = -1
    marker = ""
    for item in markers:
        marker_index = raw_text.find(item)
        if marker_index != -1:
            marker = item
            break
    if marker_index == -1:
        raise original_error
    array_start = marker_index + marker.index("[")
    array_end = raw_text.rfind("]")
    if array_end < array_start:
        raise ValueError("model output contains tool_calls marker but no closing array")
    array_text = raw_text[array_start : array_end + 1]
    try:
        tool_calls = json.loads(array_text)
    except json.JSONDecodeError:
        tool_calls = json.loads(array_text.replace('\\"', '"'))
    if not isinstance(tool_calls, list) or not tool_calls:
        raise original_error
    return {"content": "", "tool_calls": tool_calls}

# 处理：合法 JSON 后面跟着多余反引号
def _parse_json_with_backtick_tail(raw_text: str, original_error: json.JSONDecodeError) -> dict:
    text = raw_text.strip()
    try:
        candidate, end_index = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError:
        raise original_error
    trailing = text[end_index:].strip()
    if trailing and set(trailing) <= {"`"}:
        return candidate
    raise original_error

# 尝试解析 <tool_call>...</tool_call> 格式，把它转成统一的 AIMessage
def _parse_native_tool_call_blocks(raw_text: str, original_error: json.JSONDecodeError) -> dict:
    tool_calls = []
    block_pattern = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)
    function_pattern = re.compile(r"<function=([A-Za-z_][\w.-]*)>\s*(.*?)\s*</function>", re.DOTALL)
    parameter_pattern = re.compile(r"<parameter=([A-Za-z_][\w.-]*)>\s*(.*?)\s*</parameter>", re.DOTALL)
    for block in block_pattern.findall(raw_text):
        function_match = function_pattern.search(block)
        if not function_match:
            continue
        name = function_match.group(1).strip()
        body = function_match.group(2)
        args = {}
        for key, value in parameter_pattern.findall(body):
            args[key.strip()] = value.strip()
        tool_calls.append(
            {
                "id": f"call_{len(tool_calls) + 1:03d}",
                "name": name,
                "args": args,
            }
        )
    if not tool_calls:
        raise original_error
    return {"content": "", "tool_calls": tool_calls}

# 解析json -> message字典
def _candidate_to_message(candidate: dict) -> tuple[dict, dict]:
    if not isinstance(candidate, dict):
        raise ValueError("model output JSON must be an object")
    expected_keys = {"content", "tool_calls"}
    unknown_keys = set(candidate) - expected_keys
    if unknown_keys:
        raise ValueError(f"model output JSON contains unknown keys: {', '.join(sorted(unknown_keys))}")
    message = {
        "role": "assistant",
        "content": candidate.get("content", ""),
        "tool_calls": candidate.get("tool_calls", []),
    }
    validate_ai_message(message)
    has_content = bool(message["content"].strip())
    has_tool_calls = bool(message["tool_calls"])
    if has_content == has_tool_calls:
        raise ValueError("model output must contain either final content or tool calls, but not both")
    _ensure_unique_tool_call_ids(message["tool_calls"])
    parsed_candidate = {"content": message["content"], "tool_calls": message["tool_calls"]}
    return parsed_candidate, message

# 解析大模型原始输出字符串
def _parse_model_output(raw_text: str) -> tuple[dict, dict]:
    try:
        candidate = json.loads(raw_text.strip())
    except json.JSONDecodeError as exc:
        try:
            candidate = _parse_json_with_backtick_tail(raw_text, exc)
        except json.JSONDecodeError:
            try:
                candidate = _parse_tool_calls_fragment(raw_text, exc)
            except json.JSONDecodeError:
                candidate = _parse_native_tool_call_blocks(raw_text, exc)
    return _candidate_to_message(candidate)

# 解析计划输出的 JSON 字符串，返回字典
def _parse_plan_output(raw_text: str) -> dict:
    candidate = json.loads(raw_text.strip())
    if not isinstance(candidate, dict):
        raise ValueError("plan output JSON must be an object")
    raw_tasks = candidate.get("tasks")
    raw_steps = candidate.get("steps", candidate.get("plan"))
    if raw_tasks is None:
        if not isinstance(raw_steps, list) or not raw_steps or not all(isinstance(step, str) and step.strip() for step in raw_steps):
            raise ValueError("plan output must contain a non-empty tasks array or steps array")
        tool_names = candidate.get("tool_names", [])
        if tool_names is None:
            tool_names = []
        if not isinstance(tool_names, list) or not all(isinstance(name, str) for name in tool_names):
            raise ValueError("plan output tool_names must be an array of strings")
        tasks = [
            {
                "id": f"task_{index + 1:03d}",
                "task": _task_name_from_tool(tool_name),
                "args": {},
                "dependencies": [],
                "task_tools": [tool_name],
            }
            for index, tool_name in enumerate(tool_names)
        ]
        steps = [step.strip() for step in raw_steps]
    else:
        if not isinstance(raw_tasks, list) or not raw_tasks:
            raise ValueError("plan output tasks must be a non-empty array")
        tasks = []
        for index, item in enumerate(raw_tasks, 1):
            if not isinstance(item, dict):
                raise ValueError("each plan task must be an object")
            task_name = item.get("task", item.get("name"))
            if not isinstance(task_name, str) or not task_name.strip():
                raise ValueError("each plan task must contain a non-empty task field")
            args = item.get("args", {})
            if not isinstance(args, dict):
                args = {}
            dependencies = item.get("dependencies", item.get("dep", []))
            if dependencies is None:
                dependencies = []
            if not isinstance(dependencies, list):
                raise ValueError("task dependencies must be an array")
            task_tools = item.get("task_tools")
            if task_tools is None:
                task_tools = [task_name.strip()]
            if not isinstance(task_tools, list) or not all(isinstance(name, str) for name in task_tools):
                raise ValueError("task task_tools must be an array of strings")
            tasks.append(
                {
                    "id": str(item.get("id") or f"task_{index:03d}"),
                    "task": task_name.strip(),
                    "args": args,
                    "dependencies": [str(dep) for dep in dependencies],
                    "task_tools": [name.strip() for name in task_tools if name.strip()],
                }
            )
        steps = [str(step).strip() for step in raw_steps] if isinstance(raw_steps, list) else [
            f"{task['id']}: {task['task']}" for task in tasks
        ]
        tool_names = candidate.get("tool_names")
        if tool_names is None:
            tool_names = [task["task"] for task in tasks]
        if not isinstance(tool_names, list) or not all(isinstance(name, str) for name in tool_names):
            raise ValueError("plan output tool_names must be an array of strings")
    return {
        "steps": steps,
        "tasks": tasks,
        "tool_names": tool_names,
        "summary": str(candidate.get("summary", "")).strip(),
        "source": "model",
    }

# 加载 expert_models.yaml 配置文件，返回字典
def _load_expert_models(config_path: Path) -> dict:
    expert_config_path = config_path.parent / "expert_models.yaml"
    if not expert_config_path.is_file():
        return {}
    config = read_yaml(expert_config_path)
    models = config.get("expert_models", {}) if isinstance(config, dict) else {}
    return models if isinstance(models, dict) else {}

# 检查任务是否匹配模型的 task_types 或 role
def _task_matches_model(task: dict, model_entry: dict) -> bool:
    task_name = str(task.get("task", "")).lower()
    task_tools = [str(name).lower() for name in task.get("task_tools", []) if isinstance(name, str)]
    task_types = [str(name).lower() for name in model_entry.get("task_types", []) if isinstance(name, str)]
    if task_name in task_types:
        return True
    if any(task_type in task_name or task_name in task_type for task_type in task_types):
        return True
    role = str(model_entry.get("role", "")).lower()
    if role == "code_worker":
        return any(keyword in task_name for keyword in ("code", "python", "debug", "unit_test", "function"))
    if role == "light_text_worker":
        return any(keyword in task_name for keyword in ("summarize", "classify", "rewrite", "extract", "text"))
    return any(tool in task_types for tool in task_tools)

# 根据计划 plan 和 expert_models.yaml 配置，选择每个任务的工具和专家模型
def _select_resources_for_plan(plan: dict, config_path: Path) -> dict:
    expert_models = _load_expert_models(config_path)
    model_backed_tools = {"light_text_generation", "code_generation"}
    selected_plan = deepcopy(plan)
    tasks = selected_plan.get("tasks", [])
    if not isinstance(tasks, list):
        tasks = []
        selected_plan["tasks"] = tasks
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_tools = task.get("task_tools", [])
        if not isinstance(task_tools, list):
            task_tools = []
        task_tools = [tool for tool in task_tools if isinstance(tool, str) and tool.strip()]
        selected_tool = task_tools[0] if task_tools else None
        candidate_models = []
        if selected_tool in model_backed_tools:
            candidate_models = [
                str(entry.get("model_id", model_key))
                for model_key, entry in expert_models.items()
                if isinstance(entry, dict) and _task_matches_model(task, entry)
            ]
        selected_model = candidate_models[0] if candidate_models else None
        task["task_tools"] = task_tools
        task["selected_tool"] = selected_tool
        task["candidate_models"] = candidate_models
        task["selected_model"] = selected_model
        if selected_model:
            task["selection_reason"] = (
                f"Rule-based selection matched task `{task.get('task')}` to tool `{selected_tool}` "
                f"and expert model `{selected_model}`."
            )
        elif selected_tool:
            task["selection_reason"] = (
                f"Rule-based selection chose tool `{selected_tool}`; no expert model is required or matched."
            )
        else:
            task["selection_reason"] = "No candidate tool or expert model was available for this task."
    selected_plan["resource_selection"] = {
        "source": "rule_based",
        "expert_model_count": len(expert_models),
        "selected_task_count": len(tasks),
    }
    return selected_plan

# 字典转人类可读的纯文本字符串
def _plan_to_text(plan: dict) -> str:
    steps = plan.get("steps", [])
    lines = ["Plan:"]
    for index, step in enumerate(steps, 1):
        lines.append(f"{index}. {step}")
    tasks = plan.get("tasks") or []
    if tasks:
        lines.append("Task list:")
        for task in tasks:
            dependencies = task.get("dependencies") or []
            dep_text = ", ".join(dependencies) if dependencies else "none"
            task_tools = task.get("task_tools") or []
            tool_text = ", ".join(task_tools) if task_tools else "none"
            lines.append(f"- {task.get('id')}: {task.get('task')} tools={tool_text} deps={dep_text} args={json.dumps(task.get('args', {}), ensure_ascii=False)}")
    tool_names = plan.get("tool_names") or []
    if tool_names:
        lines.append("Suggested tools: " + ", ".join(tool_names))
    summary = plan.get("summary")
    if summary:
        lines.append("Plan summary: " + str(summary))
    return "\n".join(lines)

# 规划 Plan 转换成引导文本
def _inject_plan_messages(messages: list[dict], plan: dict) -> list[dict]:
    planned_messages = deepcopy(messages)
    plan_instruction = (
        "\n\nPlan-and-Execute guidance:\n"
        + _plan_to_text(plan)
        + "\nUse this plan as guidance. Still obey the final AIMessage JSON output format."
    )
    if planned_messages and planned_messages[0].get("role") == "system":
        planned_messages[0]["content"] += plan_instruction
    else:
        planned_messages.insert(0, {"role": "system", "content": plan_instruction.strip()})
    return planned_messages

# 配置字符串转 Torch 数据类型对象
def _dtype_value(torch_module: Any, configured: str) -> Any:
    if configured == "auto":
        return "auto"
    mapping = {
        "bfloat16": torch_module.bfloat16,
        "float16": torch_module.float16,
        "float32": torch_module.float32,
    }
    if configured not in mapping:
        raise ValueError(f"unsupported torch_dtype: {configured}")
    return mapping[configured]

# 模型加载缓存标识(元组)
def _model_cache_key(
    model_path: Path,
    tokenizer_path: Path,
    local_only: bool,
    trust_remote_code: bool,
    dtype: Any,
    device_map: Any,
    max_memory: Any,
) -> tuple[str, ...]:
    try:
        device_map_key = json.dumps(device_map, sort_keys=True, separators=(",", ":"))
    except TypeError:
        device_map_key = repr(device_map)
    try:
        max_memory_key = json.dumps(max_memory, sort_keys=True, separators=(",", ":"))
    except TypeError:
        max_memory_key = repr(max_memory)
    return (
        str(model_path),
        str(tokenizer_path),
        str(local_only),
        str(trust_remote_code),
        str(dtype),
        device_map_key,
        max_memory_key,
    )

# 加载模型
# 优先从全局缓存读取已加载好的模型、分词器；
# 缓存不存在时才执行加载，加载完成存入缓存，最后返回 (tokenizer, model)
def _load_model_bundle(
    auto_model: Any,
    auto_tokenizer: Any,
    model_path: Path,
    tokenizer_path: Path,
    local_only: bool,
    trust_remote_code: bool,
    dtype: Any,
    device_map: Any,
    max_memory: Any,
) -> tuple[Any, Any]:
    cache_key = _model_cache_key(
        model_path,
        tokenizer_path,
        local_only,
        trust_remote_code,
        dtype,
        device_map,
        max_memory,
    )
    cached = _MODEL_CACHE.get(cache_key)
    if cached is not None:
        print("model_cache=hit", file=sys.stderr, flush=True)
        return cached

    print("model_cache=miss", file=sys.stderr, flush=True)
    tokenizer = auto_tokenizer.from_pretrained(
        str(tokenizer_path),
        local_files_only=local_only,
        trust_remote_code=trust_remote_code,
    )
    model = auto_model.from_pretrained(
        str(model_path),
        local_files_only=local_only,
        trust_remote_code=trust_remote_code,
        dtype=dtype,
        device_map=device_map,
        max_memory=max_memory,
    )
    _MODEL_CACHE[cache_key] = (tokenizer, model)
    return tokenizer, model

# 输入原始对话消息列表 + 工具描述 schema，
# 自动组装、补全系统提示词、末尾追加格式强制提醒，生成符合工具调用规范的完整 prompt 消息列表，
# 约束大模型只能输出指定格式 JSON，防止乱输出。
def _build_prompt_messages(messages: list[dict], tools_schema: list[dict]) -> list[dict]:
    prompt_messages = deepcopy(messages)
    format_instruction = (
        "IMPORTANT OUTPUT FORMAT:\n"
        "You must return exactly one valid JSON object.\n"
        "Do not output markdown, explanations, code fences, backticks, or any text outside JSON.\n"
        'The first output character must be "{" and the last output character must be "}".\n\n'
        "Valid schema A, final answer:\n"
        '{"content":"final answer text","tool_calls":[]}\n\n'
        "Valid schema B, one or more tool calls:\n"
        '{"content":"","tool_calls":[{"id":"call_001","name":"file_reader",'
        '"args":{"path":"docs/agent_intro.txt","max_chars":2000}},'
        '{"id":"call_002","name":"calculator","args":{"expression":"23 * 17 + 9"}}]}\n\n'
        "Rules:\n"
        "- The top-level keys must be exactly content and tool_calls.\n"
        "- Use schema B when tools are needed before answering.\n"
        "- You may include multiple tool call objects in tool_calls when they are independent.\n"
        "- Use stable unique ids such as call_001, call_002, call_003.\n"
        "- Do not include final answer content in the same message as tool_calls.\n"
        "- Do not call a tool whose arguments depend on a previous tool result in the same message.\n"
        "- Never put tool_calls inside content.\n"
    )
    envelope_reminder = (
        "IMPORTANT OUTPUT FORMAT: Output the JSON object now. "
        'Your first output character must be "{" and your last output character must be "}". '
        'Use exactly the top-level keys "content" (string) and "tool_calls" (array). '
        "Choose exactly one schema: final content with an empty tool_calls array, "
        "or empty content with one or more tool calls. "
        "If multiple independent tools are needed, put all of them in the same tool_calls array. "
        "Never output markdown, backticks, explanations, or text outside the JSON."
    )
    system_instruction = (
        "\n\nAvailable tools JSON schema:\n"
        + json.dumps(tools_schema, ensure_ascii=False)
        + "\n"
        + format_instruction
    )
    # 拼接prompt
    # 1. 开头添加 system_instruction
    # 2. 最新用户添加 envelope_reminder
    # 3. 最后工具调用 envelope_reminder + 说明
    if prompt_messages and prompt_messages[0].get("role") == "system":
        prompt_messages[0]["content"] += system_instruction
    else:
        prompt_messages.insert(0, {"role": "system", "content": system_instruction.strip()})

    for message in reversed(prompt_messages):
        if message.get("role") == "user":
            message["content"] += "\n\n" + envelope_reminder
            break
    if prompt_messages[-1].get("role") == "tool":
        prompt_messages.append(
            {
                "role": "user",
                "content": (
                    envelope_reminder
                    + " The latest messages already contain tool results. If they provide the requested "
                    'information, answer with schema A now and set "tool_calls" to exactly []. Do not repeat '
                    "completed tool calls."
                ),
            }
        )
    return prompt_messages

# 输入原始对话消息列表，自动组装、补全系统提示词、末尾追加格式强制提醒，生成符合工具调用规范的完整 prompt 消息列表，
def _build_native_tool_messages(messages: list[dict]) -> list[dict]:
    prompt_messages = deepcopy(messages)
    format_instruction = (
        "\n\nIMPORTANT OUTPUT FORMAT:\n"
        "Use the model chat template native tools argument to decide which tools are available.\n"
        "Return exactly one valid JSON object and no markdown, explanations, code fences, or text outside JSON.\n"
        'For final answers use {"content":"final answer text","tool_calls":[]}.\n'
        'For tool calls use {"content":"","tool_calls":[{"id":"call_001","name":"tool_name","args":{}}]}.\n'
        "When multiple independent tools are needed, include all calls in one tool_calls array with unique ids.\n"
        "Do not include final answer content in the same message as tool_calls.\n"
    )
    envelope_reminder = (
        "IMPORTANT OUTPUT FORMAT: Output exactly one JSON object now. "
        'Use the top-level keys "content" and "tool_calls". '
        "Use the native tool list supplied to the chat template; do not invent tool names."
    )
    if prompt_messages and prompt_messages[0].get("role") == "system":
        prompt_messages[0]["content"] += format_instruction
    else:
        prompt_messages.insert(0, {"role": "system", "content": format_instruction.strip()})
    for message in reversed(prompt_messages):
        if message.get("role") == "user":
            message["content"] += "\n\n" + envelope_reminder
            break
    if prompt_messages[-1].get("role") == "tool":
        prompt_messages.append(
            {
                "role": "user",
                "content": (
                    envelope_reminder
                    + " The latest messages already contain tool results. If they provide the requested "
                    'information, answer with final content and set "tool_calls" to exactly [].'
                ),
            }
        )
    return prompt_messages

# 根据 schema_passing 参数选择不同的 prompt 生成方式，并调用 tokenizer.apply_chat_template 生成模型输入
def _apply_chat_template_with_schema_passing(
    tokenizer: Any,
    prompt_messages: list[dict],
    tools_schema: list[dict],
    schema_passing: str,
) -> tuple[Any, dict]:
    metadata = {
        "schema_passing": schema_passing,
        "requested_native_tools": schema_passing == "native_tools",
        "native_tools_applied": False,
        "fallback_to_prompt_injection": False,
        "fallback_reason": None,
    }
    common_kwargs = {
        "tokenize": True,
        "add_generation_prompt": True,
        "return_tensors": "pt",
        "return_dict": True,
        "enable_thinking": False,
    }
    if schema_passing == "native_tools":
        try:
            inputs = tokenizer.apply_chat_template(
                prompt_messages,
                tools=tools_schema,
                **common_kwargs,
            )
            metadata["native_tools_applied"] = True
            return inputs, metadata
        except Exception as exc:
            metadata["fallback_to_prompt_injection"] = True
            metadata["fallback_reason"] = f"{type(exc).__name__}: {exc}"
            fallback_messages = _build_prompt_messages(prompt_messages, tools_schema)
            inputs = tokenizer.apply_chat_template(fallback_messages, **common_kwargs)
            return inputs, metadata
    inputs = tokenizer.apply_chat_template(prompt_messages, **common_kwargs)
    return inputs, metadata

# 完整执行一轮本地大模型推理
def _prompt_json_generate(
    config_path: Path,
    config: dict,
    messages: list[dict],
    tools_schema: list[dict],
    schema_passing: str,
) -> tuple[str, dict]:
    try:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError as exc:
        raise RuntimeError("prompt_json mode requires the LLM dependencies in requirements.txt") from exc
    # 加载模型
    model_config = config.get("model", {})
    generation_config = config.get("generation", {})
    model_setting = model_config.get("model_name_or_path")
    tokenizer_setting = model_config.get("tokenizer_name_or_path", model_setting)
    if not isinstance(model_setting, str) or not isinstance(tokenizer_setting, str):
        raise ValueError("model_name_or_path and tokenizer_name_or_path are required")
    model_path = resolve_from_file(model_setting, config_path)
    tokenizer_path = resolve_from_file(tokenizer_setting, config_path)
    if not model_path.exists() or not tokenizer_path.exists():
        raise FileNotFoundError(f"local model path does not exist: {model_path}")
    local_only = bool(model_config.get("local_files_only", True))
    trust_remote_code = bool(model_config.get("trust_remote_code", False))
    dtype = _dtype_value(torch, str(model_config.get("torch_dtype", "auto")))
    tokenizer, model = _load_model_bundle(
        AutoModelForCausalLM,
        AutoTokenizer,
        model_path,
        tokenizer_path,
        local_only,
        trust_remote_code,
        dtype,
        model_config.get("device_map", "auto"),
        model_config.get("max_memory"),
    )
    # 设置输入
    if schema_passing == "prompt_injection":
        prompt_messages = _build_prompt_messages(messages, tools_schema)
    elif schema_passing == "native_tools":
        prompt_messages = _build_native_tool_messages(messages)
    else:
        raise ValueError("schema_passing must be prompt_injection or native_tools")
    inputs, schema_metadata = _apply_chat_template_with_schema_passing(
        tokenizer,
        prompt_messages,
        tools_schema,
        schema_passing,
    )
    device = next(model.parameters()).device
    inputs = inputs.to(device)
    input_length = inputs["input_ids"].shape[-1]
    options = {
        "max_new_tokens": int(generation_config.get("max_new_tokens", 1024)),
        "do_sample": bool(generation_config.get("do_sample", False)),
    }
    # 推理生成文本
    with torch.no_grad():
        generated = model.generate(**inputs, **options)
    new_tokens = generated[0][input_length:]
    schema_metadata["input_token_count"] = int(input_length)
    schema_metadata["output_token_count"] = int(new_tokens.shape[-1])
    schema_metadata["total_token_count"] = int(input_length + new_tokens.shape[-1])
    schema_metadata["schema_text_chars"] = _schema_text_chars(tools_schema)
    schema_metadata["available_tool_names"] = _tool_names_from_schema(tools_schema)
    return tokenizer.decode(new_tokens, skip_special_tokens=True), schema_metadata

# 生成计划的 prompt 消息列表
def _build_plan_messages(messages: list[dict], tools_schema: list[dict]) -> list[dict]:
    plan_messages = deepcopy(messages)
    plan_instruction = (
        "\n\nPlan-and-Execute planning step:\n"
        "Create a concise execution plan before the final AIMessage generation.\n"
        "Return exactly one valid JSON object and no markdown.\n"
        "The JSON object must contain:\n"
        "- tasks: a non-empty array of task objects. Each task object has id, task, args, dependencies, task_tools.\n"
        "- steps: a non-empty array of short strings for backward compatibility.\n"
        "- tool_names: an array of tool names that may be useful.\n"
        "- summary: a short string.\n\n"
        "Follow HuggingGPT-style task planning: parse the request into a task list, decide execution order, "
        "and express resource dependencies with dependencies or placeholders like <resource-task_001> in args. "
        "The task field is an abstract task name generated from the user request, not a tool name; "
        "put available concrete tools only in task_tools. "
        "Do not select concrete models yet.\n\n"
        "Available tools JSON schema:\n"
        + json.dumps(tools_schema, ensure_ascii=False)
        + "\n\n"
        "Example:\n"
        '{"tasks":[{"id":"task_001","task":"read_local_file","args":{"path":"docs/agent_intro.txt"},'
        '"dependencies":[],"task_tools":["file_reader"]},{"id":"task_002",'
        '"task":"calculate_expression","args":{"expression":"23 * 17 + 9"},'
        '"dependencies":[],"task_tools":["calculator"]}],'
        '"steps":["Read the requested document.","Run the requested calculation."],'
        '"tool_names":["file_reader","calculator"],'
        '"summary":"Plan independent tasks first; model selection and execution happen later."}'
    )
    if plan_messages and plan_messages[0].get("role") == "system":
        plan_messages[0]["content"] += plan_instruction
    else:
        plan_messages.insert(0, {"role": "system", "content": plan_instruction.strip()})
    for message in reversed(plan_messages):
        if message.get("role") == "user":
            message["content"] += "\n\nReturn only the planning JSON object now. Do not produce tool_calls or final answer yet."
            break
    return plan_messages

# 调用模型生成规划 JSON 原始字符串
def _prompt_json_generate_plan(config_path: Path, config: dict, messages: list[dict], tools_schema: list[dict]) -> str:
    try:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
    except ImportError as exc:
        raise RuntimeError("prompt_json mode requires the LLM dependencies in requirements.txt") from exc
    model_config = config.get("model", {})
    generation_config = config.get("generation", {})
    model_setting = model_config.get("model_name_or_path")
    tokenizer_setting = model_config.get("tokenizer_name_or_path", model_setting)
    if not isinstance(model_setting, str) or not isinstance(tokenizer_setting, str):
        raise ValueError("model_name_or_path and tokenizer_name_or_path are required")
    model_path = resolve_from_file(model_setting, config_path)
    tokenizer_path = resolve_from_file(tokenizer_setting, config_path)
    if not model_path.exists() or not tokenizer_path.exists():
        raise FileNotFoundError(f"local model path does not exist: {model_path}")
    local_only = bool(model_config.get("local_files_only", True))
    trust_remote_code = bool(model_config.get("trust_remote_code", False))
    dtype = _dtype_value(torch, str(model_config.get("torch_dtype", "auto")))
    tokenizer, model = _load_model_bundle(
        AutoModelForCausalLM,
        AutoTokenizer,
        model_path,
        tokenizer_path,
        local_only,
        trust_remote_code,
        dtype,
        model_config.get("device_map", "auto"),
        model_config.get("max_memory"),
    )
    plan_messages = _build_plan_messages(messages, tools_schema)
    inputs = tokenizer.apply_chat_template(
        plan_messages,
        tokenize=True,
        add_generation_prompt=True,
        return_tensors="pt",
        return_dict=True,
        enable_thinking=False,
    )
    device = next(model.parameters()).device
    inputs = inputs.to(device)
    input_length = inputs["input_ids"].shape[-1]
    options = {
        "max_new_tokens": min(int(generation_config.get("max_new_tokens", 1024)), 512),
        "do_sample": bool(generation_config.get("do_sample", False)),
    }
    with torch.no_grad():
        generated = model.generate(**inputs, **options)
    new_tokens = generated[0][input_length:]
    return tokenizer.decode(new_tokens, skip_special_tokens=True)

# 规划计划生成函数
def _generate_plan(
    config_path: Path,
    config: dict,
    messages: list[dict],
    tools_schema: list[dict],
    mode: str,
) -> tuple[dict, str | None, dict | None]:
    if mode == "mock":
        plan = _mock_generate_plan(messages, tools_schema)
        raw_text = json.dumps(plan, ensure_ascii=False)
        return plan, raw_text, None
    if mode == "prompt_json":
        raw_text = _prompt_json_generate_plan(config_path, config, messages, tools_schema)
        try:
            plan = _parse_plan_output(raw_text)
            return plan, raw_text, None
        except Exception as exc:
            fallback = _mock_generate_plan(messages, tools_schema)
            fallback["source"] = "fallback_after_parse_error"
            return fallback, raw_text, {"type": type(exc).__name__, "message": str(exc)}
    raise ValueError("mode must be mock or prompt_json")


def _default_tools_config(config_path: Path) -> Path:
    return config_path.parent / "tools.yaml"


def _synthesize_final_ai_message(
    config_path: Path,
    config: dict,
    messages: list[dict],
    selected_plan: dict,
    task_results: list[dict],
    mode: str,
    schema_passing: str,
) -> tuple[dict, str | None, dict | None, dict]:
    user_request = _latest_user_text(messages)
    fallback = rule_based_final_response(user_request, task_results)
    if mode == "mock":
        raw_text = json.dumps({"content": fallback["content"], "tool_calls": []}, ensure_ascii=False)
        metadata = {
            "schema_passing": schema_passing,
            "requested_native_tools": schema_passing == "native_tools",
            "native_tools_applied": None,
            "fallback_to_prompt_injection": False,
            "fallback_reason": None,
            "input_token_count": None,
            "output_token_count": None,
            "total_token_count": None,
            "schema_text_chars": 0,
            "available_tool_names": [],
            "mock_note": "mock mode uses the rule-based plan execution summary",
        }
        return fallback, raw_text, None, metadata
    try:
        final_messages = task_results_as_messages(user_request, selected_plan, task_results)
        raw_text, metadata = _prompt_json_generate(
            config_path,
            config,
            final_messages,
            [],
            schema_passing,
        )
        parsed_candidate, ai_message = _parse_model_output(raw_text)
        if ai_message.get("tool_calls"):
            raise ValueError("final synthesis must not request additional tool calls")
        metadata["final_parsed_candidate"] = parsed_candidate
        return ai_message, raw_text, None, metadata
    except Exception as exc:
        metadata = {
            "schema_passing": schema_passing,
            "requested_native_tools": schema_passing == "native_tools",
            "native_tools_applied": None,
            "fallback_to_prompt_injection": True,
            "fallback_reason": f"{type(exc).__name__}: {exc}",
            "input_token_count": None,
            "output_token_count": None,
            "total_token_count": None,
            "schema_text_chars": 0,
            "available_tool_names": [],
        }
        return fallback, None, {"type": type(exc).__name__, "message": str(exc)}, metadata


# 顶层统一入口函数
# 支持两种运行模式：mock模拟、prompt_json本地大模型推理。
def generate_ai_message(
    model_config: str,
    messages: list[dict],
    tools_schema: list[dict],
    mode: str = "prompt_json",
    artifact_dir: str | None = None,
    artifact_stem: str | None = None,
    planning: str = "none",
    schema_passing: str = "prompt_injection",
    tools_config: str | None = None,
    toolset: str | None = None,
    expert_config_path: str | None = None,
) -> dict:
    config_path, config = _load_model_config(model_config)
    messages = validate_messages(deepcopy(messages))
    if not isinstance(tools_schema, list):
        raise ValueError("tools_schema must be an array")
    if planning not in {"none", "plan_and_execute"}:
        raise ValueError("planning must be none or plan_and_execute")
    if schema_passing not in SCHEMA_PASSING_MODES:
        raise ValueError("schema_passing must be prompt_injection or native_tools")

    generated_at = now_iso()
    backend = "mock" if mode == "mock" else config.get("model", {}).get("backend", "transformers")
    plan_record = None
    task_results = None
    if planning == "plan_and_execute":
        plan, plan_raw_text, plan_error = _generate_plan(config_path, config, messages, tools_schema, mode)
        plan = _select_resources_for_plan(plan, config_path)
        execution_dir = Path(artifact_dir or "plan_execution")
        if artifact_stem:
            execution_dir = execution_dir / f"{artifact_stem}_plan_execution"
        resolved_tools_config = Path(tools_config).resolve() if tools_config else _default_tools_config(config_path)
        resolved_expert_config = Path(expert_config_path).resolve() if expert_config_path else config_path.parent / "expert_models.yaml"
        execution_config = config.get("plan_execution", {})
        if not isinstance(execution_config, dict):
            execution_config = {}
        task_results = execute_plan(
            plan,
            execution_dir,
            tools_config=resolved_tools_config,
            toolset=toolset,
            expert_config_path=resolved_expert_config,
            max_new_tokens=int(execution_config.get("max_new_tokens", 128)),
        )
        plan_record = {
            "planning": planning,
            "mode": mode,
            "backend": backend,
            "raw_text": plan_raw_text,
            "plan": plan,
            "task_results": task_results,
            "execution_dir": str(execution_dir),
            "tools_config": str(resolved_tools_config),
            "toolset": toolset,
            "expert_config_path": str(resolved_expert_config),
            "status": "partial_or_error"
            if any(item.get("status") != "success" for item in task_results)
            else "fallback"
            if plan_error
            else "success",
            "error": plan_error,
            "generated_at": generated_at,
        }
        ai_message, raw_text, final_error, schema_metadata = _synthesize_final_ai_message(
            config_path,
            config,
            messages,
            plan,
            task_results,
            mode,
            schema_passing,
        )
        parsed_candidate = {"content": ai_message["content"], "tool_calls": ai_message["tool_calls"]}
        if final_error:
            plan_record["final_synthesis_error"] = final_error
        status = "success"
        error = None
    else:
        messages_for_generation = messages

    if planning != "plan_and_execute" and mode == "mock":
        ai_message = _mock_generate(messages_for_generation)
        raw_text = json.dumps({"content": ai_message["content"], "tool_calls": ai_message["tool_calls"]}, ensure_ascii=False)
        parsed_candidate = {"content": ai_message["content"], "tool_calls": ai_message["tool_calls"]}
        schema_metadata = {
            "schema_passing": schema_passing,
            "requested_native_tools": schema_passing == "native_tools",
            "native_tools_applied": None,
            "fallback_to_prompt_injection": False,
            "fallback_reason": None,
            "input_token_count": None,
            "output_token_count": None,
            "total_token_count": None,
            "schema_text_chars": _schema_text_chars(tools_schema),
            "available_tool_names": _tool_names_from_schema(tools_schema),
            "mock_note": "mock mode records the selected schema passing strategy without loading a model",
        }
        status = "success"
        error = None
    elif planning != "plan_and_execute" and mode == "prompt_json":
        raw_text, schema_metadata = _prompt_json_generate(
            config_path,
            config,
            messages_for_generation,
            tools_schema,
            schema_passing,
        )
        try:
            parsed_candidate, ai_message = _parse_model_output(raw_text)
            status = "success"
            error = None
        except Exception as exc:
            parsed_candidate = None
            ai_message = make_ai_message(PARSE_ERROR_CONTENT, [])
            status = "error"
            error = {"type": type(exc).__name__, "message": str(exc)}
    elif planning != "plan_and_execute":
        raise ValueError("mode must be mock or prompt_json")

    raw_record = {
        "mode": mode,
        "backend": backend,
        "raw_text": raw_text,
        "parsed_candidate": parsed_candidate,
        "status": status,
        "error": error,
        "generated_at": generated_at,
        "multi_tool_enabled": True,
        "planning": planning,
        "plan": plan_record["plan"] if plan_record else None,
        "task_results": task_results,
        "schema_passing": schema_passing,
        "schema_metadata": schema_metadata,
    }
    if artifact_dir:
        raw_path, message_path, log_path = _artifact_paths(artifact_dir, artifact_stem)
        write_json(raw_record, raw_path)
        write_json(ai_message, message_path)
        plan_path = None
        if plan_record:
            plan_path = _plan_artifact_path(artifact_dir, artifact_stem)
            write_json(plan_record, plan_path)
        append_jsonl(
            {
                "timestamp": generated_at,
                "mode": mode,
                "status": status,
                "raw_output_path": str(raw_path),
                "ai_message_path": str(message_path),
                "plan_path": str(plan_path) if plan_path else None,
                "planning": planning,
                "schema_passing": schema_passing,
                "native_tools_applied": schema_metadata.get("native_tools_applied"),
                "fallback_to_prompt_injection": schema_metadata.get("fallback_to_prompt_injection"),
                "tool_call_count": len(ai_message.get("tool_calls", [])),
                "error": error,
            },
            log_path,
        )
    return {
        "ai_message": ai_message,
        "status": status,
        "error": error,
        "plan": plan_record["plan"] if plan_record else None,
        "task_results": task_results,
        "schema_metadata": schema_metadata,
    }


def compare_schema_passing_methods(
    model_config: str,
    messages: list[dict],
    tools_schema: list[dict],
    mode: str,
    artifact_dir: str,
    planning: str = "none",
) -> dict:
    generated_at = now_iso()
    results = []
    for schema_passing in ("prompt_injection", "native_tools"):
        result = generate_ai_message(
            model_config,
            messages,
            tools_schema,
            mode,
            artifact_dir,
            artifact_stem=schema_passing,
            planning=planning,
            schema_passing=schema_passing,
        )
        ai_message = result["ai_message"]
        metadata = result["schema_metadata"]
        results.append(
            {
                "schema_passing": schema_passing,
                "status": result["status"],
                "error": result["error"],
                "tool_call_count": len(ai_message.get("tool_calls", [])),
                "tool_call_names": [call.get("name") for call in ai_message.get("tool_calls", [])],
                "has_final_content": bool(ai_message.get("content", "").strip()),
                "native_tools_applied": metadata.get("native_tools_applied"),
                "fallback_to_prompt_injection": metadata.get("fallback_to_prompt_injection"),
                "fallback_reason": metadata.get("fallback_reason"),
                "input_token_count": metadata.get("input_token_count"),
                "raw_output_path": str(Path(artifact_dir) / f"{schema_passing}_raw_model_output.json"),
                "ai_message_path": str(Path(artifact_dir) / f"{schema_passing}_ai_message.json"),
            }
        )
    prompt_result = next(item for item in results if item["schema_passing"] == "prompt_injection")
    native_result = next(item for item in results if item["schema_passing"] == "native_tools")
    token_delta = None
    if prompt_result["input_token_count"] is not None and native_result["input_token_count"] is not None:
        token_delta = native_result["input_token_count"] - prompt_result["input_token_count"]
    report = {
        "generated_at": generated_at,
        "mode": mode,
        "planning": planning,
        "tool_count": len(tools_schema),
        "available_tool_names": _tool_names_from_schema(tools_schema),
        "schema_text_chars": _schema_text_chars(tools_schema),
        "comparison": results,
        "summary": {
            "same_tool_call_count": prompt_result["tool_call_count"] == native_result["tool_call_count"],
            "same_tool_call_names": prompt_result["tool_call_names"] == native_result["tool_call_names"],
            "native_minus_prompt_input_tokens": token_delta,
            "native_used_without_fallback": (
                None
                if mode == "mock"
                else bool(native_result["native_tools_applied"])
                and not bool(native_result["fallback_to_prompt_injection"])
            ),
        },
    }
    write_json(report, _schema_passing_artifact_path(artifact_dir, None))
    return report


def _batch_messages(system_prompt: str, user_text: str) -> list[dict]:
    messages = []
    if system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt.strip()})
    messages.append({"role": "user", "content": user_text})
    return messages


def _expected_calls(case: dict) -> list[dict]:
    expected = case.get("expected_tool_calls", case.get("expected"))
    if isinstance(expected, dict):
        return [expected]
    if isinstance(expected, list):
        return [item for item in expected if isinstance(item, dict)]
    return []


def _args_match(expected_args: dict, predicted_args: dict, exact: bool) -> bool:
    if not isinstance(expected_args, dict) or not isinstance(predicted_args, dict):
        return expected_args == predicted_args
    if exact and expected_args != predicted_args:
        return False
    for key, value in expected_args.items():
        if key not in predicted_args or predicted_args[key] != value:
            return False
    return True


def _match_expected_tool_calls(expected_calls: list[dict], predicted_calls: list[dict], exact_args: bool) -> dict:
    matched_indexes = set()
    matches = []
    for expected in expected_calls:
        expected_name = expected.get("name")
        expected_args = expected.get("args", {})
        match_index = None
        for index, predicted in enumerate(predicted_calls):
            if index in matched_indexes:
                continue
            if predicted.get("name") != expected_name:
                continue
            if _args_match(expected_args, predicted.get("args", {}), exact_args):
                match_index = index
                break
        if match_index is not None:
            matched_indexes.add(match_index)
            matches.append(
                {
                    "expected": expected,
                    "predicted": predicted_calls[match_index],
                    "matched": True,
                }
            )
        else:
            matches.append({"expected": expected, "predicted": None, "matched": False})
    return {
        "expected_count": len(expected_calls),
        "predicted_count": len(predicted_calls),
        "matched_count": sum(1 for item in matches if item["matched"]),
        "all_expected_matched": bool(expected_calls) and all(item["matched"] for item in matches),
        "matches": matches,
    }


def _average_number(values: list[int | float | None]) -> float | None:
    clean = [float(value) for value in values if isinstance(value, (int, float))]
    if not clean:
        return None
    return round(sum(clean) / len(clean), 3)


def _load_batch_eval_config(path: str | Path) -> tuple[Path, dict]:
    config_path = Path(path).resolve()
    config = read_json(config_path)
    if not isinstance(config, dict):
        raise ValueError("batch eval config must contain an object")
    if not isinstance(config.get("cases"), list) or not config["cases"]:
        raise ValueError("batch eval config requires a non-empty cases array")
    if not isinstance(config.get("models"), list) or not config["models"]:
        raise ValueError("batch eval config requires a non-empty models array")
    return config_path, config


def run_batch_tool_call_eval(
    batch_config_path: str,
    tools_schema: list[dict],
    outdir: str,
    mode_override: str | None = None,
    planning_override: str | None = None,
    schema_passing_override: str | None = None,
) -> dict:
    batch_path, config = _load_batch_eval_config(batch_config_path)
    output_dir = Path(outdir)
    generated_at = now_iso()
    system_prompt = str(
        config.get(
            "system_prompt",
            "You are a local tool-using agent. Select the correct tool calls before answering.",
        )
    )
    default_mode = mode_override or str(config.get("mode", "mock"))
    default_planning = planning_override or str(config.get("planning", "none"))
    default_schema_passing = schema_passing_override or str(config.get("schema_passing", "prompt_injection"))
    exact_args = bool(config.get("exact_args", False))
    cases = config["cases"]
    model_reports = []
    all_case_records = []
    for model_index, model_entry in enumerate(config["models"], 1):
        if not isinstance(model_entry, dict):
            raise ValueError("each model entry must be an object")
        model_id = _safe_id(str(model_entry.get("id", f"model_{model_index}")))
        model_config_setting = model_entry.get("model_config")
        if not isinstance(model_config_setting, str):
            raise ValueError(f"model entry {model_id} requires model_config")
        model_config = str(resolve_from_file(model_config_setting, batch_path))
        mode = mode_override or str(model_entry.get("mode", default_mode))
        planning = planning_override or str(model_entry.get("planning", default_planning))
        schema_passing = schema_passing_override or str(model_entry.get("schema_passing", default_schema_passing))
        case_records = []
        for case_index, case in enumerate(cases, 1):
            if not isinstance(case, dict):
                raise ValueError("each batch case must be an object")
            case_id = _safe_id(str(case.get("id", f"case_{case_index:03d}")))
            user_text = case.get("user", case.get("user_input"))
            if not isinstance(user_text, str) or not user_text.strip():
                raise ValueError(f"case {case_id} requires user or user_input")
            messages = _batch_messages(system_prompt, user_text)
            artifact_stem = f"{model_id}_{case_id}"
            result = generate_ai_message(
                model_config,
                messages,
                tools_schema,
                mode,
                str(output_dir / "case_outputs"),
                artifact_stem=artifact_stem,
                planning=planning,
                schema_passing=schema_passing,
            )
            ai_message = result["ai_message"]
            predicted_calls = ai_message.get("tool_calls", [])
            expected = _expected_calls(case)
            match = _match_expected_tool_calls(expected, predicted_calls, exact_args)
            record = {
                "model_id": model_id,
                "case_id": case_id,
                "mode": mode,
                "planning": planning,
                "schema_passing": schema_passing,
                "status": result["status"],
                "error": result["error"],
                "expected_tool_calls": expected,
                "predicted_tool_calls": predicted_calls,
                "match": match,
                "success": result["status"] == "success" and match["all_expected_matched"],
                "input_token_count": result["schema_metadata"].get("input_token_count"),
                "output_token_count": result["schema_metadata"].get("output_token_count"),
                "total_token_count": result["schema_metadata"].get("total_token_count"),
                "native_tools_applied": result["schema_metadata"].get("native_tools_applied"),
                "fallback_to_prompt_injection": result["schema_metadata"].get("fallback_to_prompt_injection"),
                "raw_output_path": str(output_dir / "case_outputs" / f"{artifact_stem}_raw_model_output.json"),
                "ai_message_path": str(output_dir / "case_outputs" / f"{artifact_stem}_ai_message.json"),
            }
            case_records.append(record)
            all_case_records.append(record)
        total_cases = len(case_records)
        success_count = sum(1 for item in case_records if item["success"])
        parse_error_count = sum(1 for item in case_records if item["status"] != "success")
        model_reports.append(
            {
                "model_id": model_id,
                "label": model_entry.get("label", model_id),
                "model_config": model_config,
                "mode": mode,
                "planning": planning,
                "schema_passing": schema_passing,
                "total_cases": total_cases,
                "success_count": success_count,
                "failure_count": total_cases - success_count,
                "success_rate": round(success_count / total_cases, 4) if total_cases else 0.0,
                "parse_error_count": parse_error_count,
                "parse_error_rate": round(parse_error_count / total_cases, 4) if total_cases else 0.0,
                "avg_input_tokens": _average_number([item["input_token_count"] for item in case_records]),
                "avg_output_tokens": _average_number([item["output_token_count"] for item in case_records]),
                "avg_total_tokens": _average_number([item["total_token_count"] for item in case_records]),
                "native_tools_applied_count": sum(1 for item in case_records if item["native_tools_applied"] is True),
                "fallback_count": sum(1 for item in case_records if item["fallback_to_prompt_injection"] is True),
                "case_records": case_records,
            }
        )
    report = {
        "generated_at": generated_at,
        "batch_config": str(batch_path),
        "tool_count": len(tools_schema),
        "available_tool_names": _tool_names_from_schema(tools_schema),
        "schema_text_chars": _schema_text_chars(tools_schema),
        "exact_args": exact_args,
        "total_models": len(model_reports),
        "total_cases": len(cases),
        "models": model_reports,
        "case_records": all_case_records,
    }
    write_json(report, output_dir / "batch_tool_call_eval_report.json")
    return report

# 添加planning参数 + schema_passing参数
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate one multi-tool-capable AIMessage with a local or mock LLM.")
    parser.add_argument("--model_config")
    parser.add_argument("--messages")
    parser.add_argument("--tools_schema", required=True)
    parser.add_argument("--mode", choices=["mock", "prompt_json"])
    parser.add_argument("--planning", choices=["none", "plan_and_execute"])
    parser.add_argument("--schema_passing", choices=sorted(SCHEMA_PASSING_MODES))
    parser.add_argument("--compare_schema_passing", action="store_true")
    parser.add_argument("--batch_eval")
    parser.add_argument("--outdir", required=True)
    return parser

# 主函数
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        outdir = resolve_cli_path(args.outdir)
        tools_schema = read_json(resolve_cli_path(args.tools_schema))
        if args.batch_eval:
            run_batch_tool_call_eval(
                str(resolve_cli_path(args.batch_eval)),
                tools_schema,
                str(outdir),
                mode_override=args.mode,
                planning_override=args.planning,
                schema_passing_override=args.schema_passing,
            )
            print(outdir / "batch_tool_call_eval_report.json")
            return 0
        if not args.model_config or not args.messages or not args.mode:
            raise ValueError("single-run mode requires --model_config, --messages, and --mode")
        model_config = str(resolve_cli_path(args.model_config))
        messages = read_json(resolve_cli_path(args.messages))
        if args.compare_schema_passing:
            compare_schema_passing_methods(
                model_config,
                messages,
                tools_schema,
                args.mode,
                str(outdir),
                planning=args.planning or "none",
            )
            print(outdir / "schema_passing_report.json")
        else:
            generate_ai_message(
                model_config,
                messages,
                tools_schema,
                args.mode,
                str(outdir),
                planning=args.planning or "none",
                schema_passing=args.schema_passing or "prompt_injection",
            )
            print(outdir / "ai_message.json")
        return 0
    except Exception as exc:
        print(f"fatal: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
