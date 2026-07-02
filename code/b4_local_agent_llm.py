# from __future__ import annotations

# import argparse
# import json
# import re
# import sys
# from copy import deepcopy
# from pathlib import Path
# from typing import Any

# from common.io_utils import append_jsonl, read_json, read_yaml, write_json
# from common.logging_utils import now_iso
# from common.path_utils import resolve_cli_path, resolve_from_file
# from common.schemas import make_ai_message, validate_ai_message, validate_messages


# PARSE_ERROR_CONTENT = "模型输出解析失败，无法生成有效工具调用或最终回答。"
# _MODEL_CACHE: dict[tuple[str, ...], tuple[Any, Any]] = {}


# def _load_model_config(model_config: str | Path) -> tuple[Path, dict]:
#     path = Path(model_config).resolve()
#     config = read_yaml(path)
#     if not isinstance(config, dict):
#         raise ValueError("model.yaml must contain an object")
#     return path, config


# def _artifact_paths(artifact_dir: str | Path, stem: str | None) -> tuple[Path, Path, Path]:
#     directory = Path(artifact_dir)
#     prefix = f"{stem}_" if stem else ""
#     return (
#         directory / f"{prefix}raw_model_output.json",
#         directory / f"{prefix}ai_message.json",
#         directory / "llm_run_log.jsonl",
#     )


# def _extract_tool_result(message: dict) -> dict:
#     try:
#         result = json.loads(message["content"])
#     except (KeyError, json.JSONDecodeError, TypeError) as exc:
#         raise ValueError("ToolMessage content is not a SkillResult JSON string") from exc
#     if not isinstance(result, dict):
#         raise ValueError("ToolMessage content must decode to an object")
#     return result


# def _three_points(text: str) -> list[str]:
#     parts = [part.strip(" \t\r\n。") for part in re.split(r"\n+|(?<=[。！？!?])", text) if part.strip()]
#     points = []
#     for part in parts:
#         if part not in points:
#             points.append(part)
#         if len(points) == 3:
#             break
#     while len(points) < 3:
#         points.append("工具结果未提供更多可提取内容")
#     return points


# def _mock_generate(messages: list[dict]) -> dict:
#     tool_messages = [message for message in messages if message.get("role") == "tool"]
#     if not tool_messages:
#         return make_ai_message(
#             "",
#             [
#                 {
#                     "id": "call_001",
#                     "name": "file_reader",
#                     "args": {"path": "docs/agent_intro.txt", "max_chars": 2000},
#                 }
#             ],
#         )
#     latest = tool_messages[-1]
#     result = _extract_tool_result(latest)
#     if latest.get("status") != "success" or result.get("status") != "success":
#         error = result.get("error") or {}
#         detail = error.get("message", "未知工具错误") if isinstance(error, dict) else str(error)
#         return make_ai_message(f"工具调用失败，无法完成请求：{detail}", [])
#     output = result.get("output") or {}
#     content = output.get("content") if isinstance(output, dict) else None
#     if not isinstance(content, str) or not content.strip():
#         content = json.dumps(output, ensure_ascii=False)
#     points = _three_points(content)
#     answer = "三条中文要点如下：\n" + "\n".join(f"{index}. {point}" for index, point in enumerate(points, 1))
#     return make_ai_message(answer, [])


# def _parse_tool_calls_fragment(raw_text: str, original_error: json.JSONDecodeError) -> dict:
#     markers = ['"tool_calls":[', '\\"tool_calls\\":[']
#     marker_index = -1
#     marker = ""
#     for item in markers:
#         marker_index = raw_text.find(item)
#         if marker_index != -1:
#             marker = item
#             break
#     if marker_index == -1:
#         raise original_error
#     array_start = marker_index + marker.index("[")
#     array_end = raw_text.rfind("]")
#     if array_end < array_start:
#         raise ValueError("model output contains tool_calls marker but no closing array")
#     array_text = raw_text[array_start : array_end + 1]
#     try:
#         tool_calls = json.loads(array_text)
#     except json.JSONDecodeError:
#         tool_calls = json.loads(array_text.replace('\\"', '"'))
#     if not isinstance(tool_calls, list) or not tool_calls:
#         raise original_error
#     return {"content": "", "tool_calls": tool_calls}


# def _parse_json_with_backtick_tail(raw_text: str, original_error: json.JSONDecodeError) -> dict:
#     text = raw_text.strip()
#     try:
#         candidate, end_index = json.JSONDecoder().raw_decode(text)
#     except json.JSONDecodeError:
#         raise original_error
#     trailing = text[end_index:].strip()
#     if trailing and set(trailing) <= {"`"}:
#         return candidate
#     raise original_error


# def _candidate_to_message(candidate: dict) -> tuple[dict, dict]:
#     if not isinstance(candidate, dict):
#         raise ValueError("model output JSON must be an object")
#     expected_keys = {"content", "tool_calls"}
#     unknown_keys = set(candidate) - expected_keys
#     if unknown_keys:
#         raise ValueError(f"model output JSON contains unknown keys: {', '.join(sorted(unknown_keys))}")
#     message = {
#         "role": "assistant",
#         "content": candidate.get("content", ""),
#         "tool_calls": candidate.get("tool_calls", []),
#     }
#     validate_ai_message(message)
#     has_content = bool(message["content"].strip())
#     has_tool_calls = bool(message["tool_calls"])
#     if has_content == has_tool_calls:
#         raise ValueError("model output must contain either final content or tool calls, but not both")
#     parsed_candidate = {"content": message["content"], "tool_calls": message["tool_calls"]}
#     return parsed_candidate, message


# def _parse_model_output(raw_text: str) -> tuple[dict, dict]:
#     try:
#         candidate = json.loads(raw_text.strip())
#     except json.JSONDecodeError as exc:
#         try:
#             candidate = _parse_json_with_backtick_tail(raw_text, exc)
#         except json.JSONDecodeError:
#             candidate = _parse_tool_calls_fragment(raw_text, exc)
#     return _candidate_to_message(candidate)


# def _dtype_value(torch_module: Any, configured: str) -> Any:
#     if configured == "auto":
#         return "auto"
#     mapping = {
#         "bfloat16": torch_module.bfloat16,
#         "float16": torch_module.float16,
#         "float32": torch_module.float32,
#     }
#     if configured not in mapping:
#         raise ValueError(f"unsupported torch_dtype: {configured}")
#     return mapping[configured]


# def _model_cache_key(
#     model_path: Path,
#     tokenizer_path: Path,
#     local_only: bool,
#     trust_remote_code: bool,
#     dtype: Any,
#     device_map: Any,
#     max_memory: Any,
# ) -> tuple[str, ...]:
#     try:
#         device_map_key = json.dumps(device_map, sort_keys=True, separators=(",", ":"))
#     except TypeError:
#         device_map_key = repr(device_map)
#     try:
#         max_memory_key = json.dumps(max_memory, sort_keys=True, separators=(",", ":"))
#     except TypeError:
#         max_memory_key = repr(max_memory)
#     return (
#         str(model_path),
#         str(tokenizer_path),
#         str(local_only),
#         str(trust_remote_code),
#         str(dtype),
#         device_map_key,
#         max_memory_key,
#     )


# def _load_model_bundle(
#     auto_model: Any,
#     auto_tokenizer: Any,
#     model_path: Path,
#     tokenizer_path: Path,
#     local_only: bool,
#     trust_remote_code: bool,
#     dtype: Any,
#     device_map: Any,
#     max_memory: Any,
# ) -> tuple[Any, Any]:
#     cache_key = _model_cache_key(
#         model_path,
#         tokenizer_path,
#         local_only,
#         trust_remote_code,
#         dtype,
#         device_map,
#         max_memory,
#     )
#     cached = _MODEL_CACHE.get(cache_key)
#     if cached is not None:
#         print("model_cache=hit", file=sys.stderr, flush=True)
#         return cached

#     print("model_cache=miss", file=sys.stderr, flush=True)
#     tokenizer = auto_tokenizer.from_pretrained(
#         str(tokenizer_path),
#         local_files_only=local_only,
#         trust_remote_code=trust_remote_code,
#     )
#     model = auto_model.from_pretrained(
#         str(model_path),
#         local_files_only=local_only,
#         trust_remote_code=trust_remote_code,
#         dtype=dtype,
#         device_map=device_map,
#         max_memory=max_memory,
#     )
#     _MODEL_CACHE[cache_key] = (tokenizer, model)
#     return tokenizer, model


# def _build_prompt_messages(messages: list[dict], tools_schema: list[dict]) -> list[dict]:
#     prompt_messages = deepcopy(messages)
#     format_instruction = (
#         "IMPORTANT OUTPUT FORMAT:\n"
#         "You must return exactly one valid JSON object.\n"
#         "Do not output markdown.\n"
#         "Do not output explanations.\n"
#         "Do not output code fences or backticks.\n"
#         'The first output character must be "{" and the last output character must be "}".\n\n'
#         "Valid schema A:\n"
#         '{"content":"final answer text","tool_calls":[]}\n\n'
#         "Valid schema B:\n"
#         '{"content":"","tool_calls":[{"id":"call_001","name":"file_reader",'
#         '"args":{"path":"docs/agent_intro.txt","max_chars":2000}}]}\n\n'
#         "The top-level keys must be exactly:\n"
#         "- content: string\n"
#         "- tool_calls: array\n\n"
#         "Never put tool_calls inside content.\n"
#         'Never output {"content":"tool_calls": ...}.'
#     )
#     envelope_reminder = (
#         "IMPORTANT OUTPUT FORMAT: Output the JSON object now. "
#         'Your first output character must be "{" and your last output character must be "}". '
#         "Never output a backtick, Markdown, a code block, an explanation, or text outside the JSON. "
#         'Use exactly the top-level keys "content" (string) and "tool_calls" (array). '
#         "Choose exactly one schema: final content with an empty tool_calls array, or empty content with tool calls. "
#         'Never put tool_calls inside content. Never output {"content":"tool_calls": ...}.'
#     )
#     system_instruction = (
#         "\n\nAvailable tools JSON schema:\n"
#         + json.dumps(tools_schema, ensure_ascii=False)
#         + "\n"
#         + format_instruction
#     )
#     if prompt_messages and prompt_messages[0].get("role") == "system":
#         prompt_messages[0]["content"] += system_instruction
#     else:
#         prompt_messages.insert(0, {"role": "system", "content": system_instruction.strip()})

#     for message in reversed(prompt_messages):
#         if message.get("role") == "user":
#             message["content"] += "\n\n" + envelope_reminder
#             break
#     if prompt_messages[-1].get("role") == "tool":
#         prompt_messages.append(
#             {
#                 "role": "user",
#                 "content": (
#                     envelope_reminder
#                     + " The latest ToolMessage already contains a tool result. If it provides the requested "
#                     'information, answer with schema A now and set "tool_calls" to exactly []. Do not repeat the '
#                     "completed tool call."
#                 ),
#             }
#         )
#     return prompt_messages


# def _prompt_json_generate(config_path: Path, config: dict, messages: list[dict], tools_schema: list[dict]) -> str:
#     try:
#         import torch
#         from transformers import AutoModelForCausalLM, AutoTokenizer
#     except ImportError as exc:
#         raise RuntimeError("prompt_json mode requires requirements-llm.txt") from exc
#     model_config = config.get("model", {})
#     generation_config = config.get("generation", {})
#     model_setting = model_config.get("model_name_or_path")
#     tokenizer_setting = model_config.get("tokenizer_name_or_path", model_setting)
#     if not isinstance(model_setting, str) or not isinstance(tokenizer_setting, str):
#         raise ValueError("model_name_or_path and tokenizer_name_or_path are required")
#     model_path = resolve_from_file(model_setting, config_path)
#     tokenizer_path = resolve_from_file(tokenizer_setting, config_path)
#     if not model_path.exists() or not tokenizer_path.exists():
#         raise FileNotFoundError(f"local model path does not exist: {model_path}")
#     local_only = bool(model_config.get("local_files_only", True))
#     trust_remote_code = bool(model_config.get("trust_remote_code", False))
#     dtype = _dtype_value(torch, str(model_config.get("torch_dtype", "auto")))
#     tokenizer, model = _load_model_bundle(
#         AutoModelForCausalLM,
#         AutoTokenizer,
#         model_path,
#         tokenizer_path,
#         local_only,
#         trust_remote_code,
#         dtype,
#         model_config.get("device_map", "auto"),
#         model_config.get("max_memory"),
#     )
#     prompt_messages = _build_prompt_messages(messages, tools_schema)
#     inputs = tokenizer.apply_chat_template(
#         prompt_messages,
#         tokenize=True,
#         add_generation_prompt=True,
#         return_tensors="pt",
#         return_dict=True,
#         enable_thinking=False,
#     )
#     device = next(model.parameters()).device
#     inputs = inputs.to(device)
#     input_length = inputs["input_ids"].shape[-1]
#     options = {
#         "max_new_tokens": int(generation_config.get("max_new_tokens", 1024)),
#         "do_sample": bool(generation_config.get("do_sample", False)),
#     }
#     with torch.no_grad():
#         generated = model.generate(**inputs, **options)
#     new_tokens = generated[0][input_length:]
#     return tokenizer.decode(new_tokens, skip_special_tokens=True)


# def generate_ai_message(
#     model_config: str,
#     messages: list[dict],
#     tools_schema: list[dict],
#     mode: str = "prompt_json",
#     artifact_dir: str | None = None,
#     artifact_stem: str | None = None,
# ) -> dict:
#     config_path, config = _load_model_config(model_config)
#     messages = validate_messages(deepcopy(messages))
#     if not isinstance(tools_schema, list):
#         raise ValueError("tools_schema must be an array")
#     generated_at = now_iso()
#     backend = "mock" if mode == "mock" else config.get("model", {}).get("backend", "transformers")
#     if mode == "mock":
#         ai_message = _mock_generate(messages)
#         raw_text = json.dumps({"content": ai_message["content"], "tool_calls": ai_message["tool_calls"]}, ensure_ascii=False)
#         parsed_candidate = {"content": ai_message["content"], "tool_calls": ai_message["tool_calls"]}
#         status = "success"
#         error = None
#     elif mode == "prompt_json":
#         raw_text = _prompt_json_generate(config_path, config, messages, tools_schema)
#         try:
#             parsed_candidate, ai_message = _parse_model_output(raw_text)
#             status = "success"
#             error = None
#         except Exception as exc:
#             parsed_candidate = None
#             ai_message = make_ai_message(PARSE_ERROR_CONTENT, [])
#             status = "error"
#             error = {"type": type(exc).__name__, "message": str(exc)}
#     else:
#         raise ValueError("mode must be mock or prompt_json")
#     raw_record = {
#         "mode": mode,
#         "backend": backend,
#         "raw_text": raw_text,
#         "parsed_candidate": parsed_candidate,
#         "status": status,
#         "error": error,
#         "generated_at": generated_at,
#     }
#     if artifact_dir:
#         raw_path, message_path, log_path = _artifact_paths(artifact_dir, artifact_stem)
#         write_json(raw_record, raw_path)
#         write_json(ai_message, message_path)
#         append_jsonl(
#             {
#                 "timestamp": generated_at,
#                 "mode": mode,
#                 "status": status,
#                 "raw_output_path": str(raw_path),
#                 "ai_message_path": str(message_path),
#                 "error": error,
#             },
#             log_path,
#         )
#     return {
#         "ai_message": ai_message,
#         "status": status,
#         "error": error,
#     }


# def build_parser() -> argparse.ArgumentParser:
#     parser = argparse.ArgumentParser(description="Generate one AIMessage with a local or mock LLM.")
#     parser.add_argument("--model_config", required=True)
#     parser.add_argument("--messages", required=True)
#     parser.add_argument("--tools_schema", required=True)
#     parser.add_argument("--mode", choices=["mock", "prompt_json"], required=True)
#     parser.add_argument("--outdir", required=True)
#     return parser


# def main(argv: list[str] | None = None) -> int:
#     args = build_parser().parse_args(argv)
#     try:
#         outdir = resolve_cli_path(args.outdir)
#         generate_ai_message(
#             str(resolve_cli_path(args.model_config)),
#             read_json(resolve_cli_path(args.messages)),
#             read_json(resolve_cli_path(args.tools_schema)),
#             args.mode,
#             str(outdir),
#         )
#         print(outdir / "ai_message.json")
#         return 0
#     except Exception as exc:
#         print(f"fatal: {type(exc).__name__}: {exc}", file=sys.stderr)
#         return 1


# if __name__ == "__main__":
#     raise SystemExit(main())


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

PARSE_ERROR_CONTENT = "模型输出解析失败，无法生成有效工具调用或最终回答。"
_MODEL_CACHE: dict[tuple[str, ...], tuple[Any, Any]] = {}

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


def _extract_mock_search_query(user_text: str) -> str:
    match = re.search(r"搜索[“\"]([^”\"]+)[”\"]", user_text)
    if match:
        query = match.group(1).strip()
        if query:
            return query
    return "Agent tool calling local skill function demo"


def _mock_search_results(query: str) -> list[dict]:
    if "东北大学" in query:
        return [
            {
                "title": "东北大学 - 学校简介",
                "url": "https://www.neu.edu.cn/",
                "snippet": "东北大学是教育部直属全国重点大学，主校区位于辽宁沈阳，是国家“双一流”建设高校。",
            },
            {
                "title": "东北大学本科招生信息",
                "url": "https://zs.neu.edu.cn/",
                "snippet": "学校以工科为优势，覆盖理学、工学、管理学、文学、法学、经济学等多个学科门类。",
            },
        ]
    return [
        {
            "title": "Agent Tool Calling Demo",
            "url": "https://example.com/agent-tool-calling",
            "snippet": "A local Agent can call registered skills through a structured tool call protocol.",
        },
        {
            "title": "Skill Function Interface",
            "url": "https://example.com/skill-interface",
            "snippet": "Skill functions use JSON inputs and structured outputs so an Agent can consume results reliably.",
        },
    ]


def _mock_generate(messages: list[dict]) -> dict:
    tool_messages = [message for message in messages if message.get("role") == "tool"]
    if tool_messages:
        return _mock_answer_from_tool_messages(tool_messages)
    return make_ai_message("", _mock_tool_calls_for_request(_latest_user_text(messages)))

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
            candidate = _parse_tool_calls_fragment(raw_text, exc)
    return _candidate_to_message(candidate)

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

# 完整执行一轮本地大模型推理
def _prompt_json_generate(config_path: Path, config: dict, messages: list[dict], tools_schema: list[dict]) -> str:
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
    prompt_messages = _build_prompt_messages(messages, tools_schema)
    inputs = tokenizer.apply_chat_template(
        prompt_messages,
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
        "max_new_tokens": int(generation_config.get("max_new_tokens", 1024)),
        "do_sample": bool(generation_config.get("do_sample", False)),
    }
    # 推理生成文本
    with torch.no_grad():
        generated = model.generate(**inputs, **options)
    new_tokens = generated[0][input_length:]
    return tokenizer.decode(new_tokens, skip_special_tokens=True)

# 顶层统一入口函数
# 支持两种运行模式：mock模拟、prompt_json本地大模型推理。
def generate_ai_message(
    model_config: str,
    messages: list[dict],
    tools_schema: list[dict],
    mode: str = "prompt_json",
    artifact_dir: str | None = None,
    artifact_stem: str | None = None,
) -> dict:
    # 初始化操作
    config_path, config = _load_model_config(model_config)
    messages = validate_messages(deepcopy(messages))
    if not isinstance(tools_schema, list):
        raise ValueError("tools_schema must be an array")
    generated_at = now_iso()
    backend = "mock" if mode == "mock" else config.get("model", {}).get("backend", "transformers")
    # mock模式
    if mode == "mock":
        ai_message = _mock_generate(messages)
        raw_text = json.dumps({"content": ai_message["content"], "tool_calls": ai_message["tool_calls"]}, ensure_ascii=False)
        parsed_candidate = {"content": ai_message["content"], "tool_calls": ai_message["tool_calls"]}
        status = "success"
        error = None
    # 真实模式
    elif mode == "prompt_json":
        raw_text = _prompt_json_generate(config_path, config, messages, tools_schema)
        try:
            parsed_candidate, ai_message = _parse_model_output(raw_text)
            status = "success"
            error = None
        except Exception as exc:
            parsed_candidate = None
            ai_message = make_ai_message(PARSE_ERROR_CONTENT, [])
            status = "error"
            error = {"type": type(exc).__name__, "message": str(exc)}
    else:
        raise ValueError("mode must be mock or prompt_json")
    # 推理记录
    raw_record = {
        "mode": mode,
        "backend": backend,
        "raw_text": raw_text,
        "parsed_candidate": parsed_candidate,
        "status": status,
        "error": error,
        "generated_at": generated_at,
        "multi_tool_enabled": True,         # 拓展1 新增
    }
    # 文件输出
    if artifact_dir:
        raw_path, message_path, log_path = _artifact_paths(artifact_dir, artifact_stem)
        write_json(raw_record, raw_path)
        write_json(ai_message, message_path)
        append_jsonl(
            {
                "timestamp": generated_at,
                "mode": mode,
                "status": status,
                "raw_output_path": str(raw_path),
                "ai_message_path": str(message_path),
                "tool_call_count": len(ai_message.get("tool_calls", [])),   # 拓展1 新增
                "error": error,
            },
            log_path,
        )
    return {
        "ai_message": ai_message,
        "status": status,
        "error": error,
    }

# 参数解析
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate one multi-tool-capable AIMessage with a local or mock LLM.")
    parser.add_argument("--model_config", required=True)
    parser.add_argument("--messages", required=True)
    parser.add_argument("--tools_schema", required=True)
    parser.add_argument("--mode", choices=["mock", "prompt_json"], required=True)
    parser.add_argument("--outdir", required=True)
    return parser

# 主函数
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        outdir = resolve_cli_path(args.outdir)
        generate_ai_message(
            str(resolve_cli_path(args.model_config)),
            read_json(resolve_cli_path(args.messages)),
            read_json(resolve_cli_path(args.tools_schema)),
            args.mode,
            str(outdir),
        )
        print(outdir / "ai_message.json")
        return 0
    except Exception as exc:
        print(f"fatal: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
