from __future__ import annotations

import argparse
import hashlib
import importlib
import inspect
import json
import sys
from copy import deepcopy
from pathlib import Path
from time import perf_counter
from typing import Any, get_args, get_origin, get_type_hints

from common.io_utils import append_jsonl, read_json, read_yaml, write_json
from common.logging_utils import now_iso
from common.path_utils import bootstrap_project_root, resolve_cli_path, resolve_from_file
from common.schemas import make_skill_result, make_tool_message, normalize_tool_call


bootstrap_project_root()


JSON_TYPES = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "object": dict,
    "array": list,
}
INJECTED_PARAMETERS = {"data_root", "output_dir"}


def _load_tools_config(tools_config: str | Path) -> tuple[Path, dict]:
    config_path = Path(tools_config).resolve()
    config = read_yaml(config_path)
    if not isinstance(config, dict):
        raise ValueError("tools.yaml must contain an object")
    if not isinstance(config.get("tools"), dict) or not isinstance(config.get("toolsets"), dict):
        raise ValueError("tools.yaml must define tools and toolsets")
    return config_path, config


def _resolve_toolset(config: dict, toolset: str | None) -> tuple[str, list[str]]:
    # tool选择
    selected = toolset or config.get("default_toolset")
    if not isinstance(selected, str) or selected not in config["toolsets"]:
        raise ValueError(f"toolset does not exist: {selected}")
    names = config["toolsets"][selected]
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError(f"toolset {selected} must be a list of tool names")
    return selected, names


def _load_tool_function(definition: dict) -> Any:
    try:
        module = importlib.import_module(definition["module"])
        return getattr(module, definition["function"])
    except (ImportError, AttributeError, KeyError) as exc:
        raise RuntimeError(f"cannot load configured tool function: {exc}") from exc


def _json_schema_from_annotation(annotation: Any) -> dict:
    # param.annotation
    if annotation is inspect.Signature.empty:
        return {"type": "string"}
    if isinstance(annotation, str):
        normalized = annotation.replace(" ", "").lower()
        if normalized in {"str", "string"}:
            return {"type": "string"}
        if normalized in {"int", "integer"}:
            return {"type": "integer"}
        if normalized in {"float", "number"}:
            return {"type": "number"}
        if normalized in {"bool", "boolean"}:
            return {"type": "boolean"}
        if normalized.startswith("list[") or normalized.startswith("list|"):
            return {"type": "array"}
        if normalized.startswith("dict[") or normalized == "dict":
            return {"type": "object"}
        return {"type": "string"}
    # 对于 list[str] 等复杂类型拆出类型来源和内部参数
    origin = get_origin(annotation)
    args = get_args(annotation)
    # 处理普通非嵌套类型，转为json schema字符串类型
    if origin is None:
        if annotation is str or annotation is Path:
            return {"type": "string"}
        if annotation is int:
            return {"type": "integer"}
        if annotation is float:
            return {"type": "number"}
        if annotation is bool:
            return {"type": "boolean"}
        if annotation is dict:
            return {"type": "object"}
        if annotation is list:
            return {"type": "array"}
        return {"type": "string"}
    # 针对 annotation = int | None 的情况返回排除了None后的
    if str(origin) in {"typing.Union", "types.UnionType"} or origin.__class__.__name__ == "UnionType":
        non_none = [item for item in args if item is not type(None)]
        return _json_schema_from_annotation(non_none[0]) if non_none else {"type": "string"}
    # 针对嵌套类型
    if origin in {list, tuple, set}:
        schema = {"type": "array"}
        if args:
            schema["items"] = _json_schema_from_annotation(args[0])
        return schema
    if origin is dict:
        return {"type": "object"}
    return {"type": "string"}


def _infer_parameters_from_function(function: Any) -> tuple[dict, list[str], list[str]]:
    # 取函数签名
    signature = inspect.signature(function)
    # 读取函数类型注解
    try:
        type_hints = get_type_hints(function)
    except Exception:
        type_hints = {}
    
    properties = {}
    required = []
    injected = []

    for name, param in signature.parameters.items():
        # data_root 和 output_dir 注入信息不暴露给llm
        if name in INJECTED_PARAMETERS:
            injected.append(name)
            continue
        # 跳过 *args 和 **kwargs
        if param.kind in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}:
            continue
        # 处理普通参数
        # 先去 type_hints 里找参数 name 对应的类型；如果找不到，就用 param.annotation
        annotation = type_hints.get(name, param.annotation)
        # 解析出这个参数的类型
        schema = _json_schema_from_annotation(annotation)
        # 添加默认描述
        schema.setdefault("description", f"Inferred from Python parameter `{name}`.")
        # 有默认值在schema中添加字段，无默认值放到必填序列
        if param.default is not inspect.Parameter.empty:
            default = param.default
            if default is not None and isinstance(default, (str, int, float, bool, list, dict)):
                schema["default"] = default
        else:
            required.append(name)
        properties[name] = schema
    # 返回推断结果。
    return properties, required, injected


def _schema_from_function(definition: dict, configured_parameters: dict | None = None) -> tuple[dict, dict]:
    '''从真实 Python 函数签名推断参数'''
    function = _load_tool_function(definition)
    inferred_properties, inferred_required, injected = _infer_parameters_from_function(function)
    configured_parameters = configured_parameters or {} # 只在merged中有效
    properties = {}
    for name, inferred in inferred_properties.items():
        merged = dict(inferred)
        configured = configured_parameters.get(name)
        # 从tools.yaml合并函数描述以及数组类型
        if isinstance(configured, dict):
            if configured.get("description"):
                merged["description"] = configured["description"]
            if configured.get("items") and merged.get("type") == "array":
                merged["items"] = configured["items"]
        properties[name] = merged
    return (
        {
            "type": "object",
            "properties": properties,
            "required": inferred_required,
            "additionalProperties": False,
        },
        {"injected_parameters": injected},
    )


def _schema_audit(tool_name: str, definition: dict) -> dict:
    '''
        missing_parameters_in_tools_yaml
        Python 函数有这个参数，但 tools.yaml 没写。

        extra_parameters_in_tools_yaml
        tools.yaml 写了这个参数，但 Python 函数没有。

        type_mismatch
        同一个参数，tools.yaml 和 Python 类型不一致。

        required_mismatch
        必填参数列表不一致。

        它的作用是保障：

        LLM 看到的工具 schema
        和
        B2 里真实可调用的 Python 函数
        保持一致
    '''
    # 取出参数定义和必填参数列表
    configured_parameters = definition.get("parameters", {})
    configured_required = definition.get("required", [])
    # 加载函数
    function = _load_tool_function(definition)
    # 得到参数schema
    inferred_properties, inferred_required, injected = _infer_parameters_from_function(function)
    # 取tool.yaml 和 python函数的参数组成集合
    configured_names = set(configured_parameters) if isinstance(configured_parameters, dict) else set()
    inferred_names = set(inferred_properties)
    # 检查同名参数类型以及必填参数是否一致
    type_mismatches = []
    if isinstance(configured_parameters, dict):
        for name in sorted(configured_names & inferred_names):
            configured_type = configured_parameters[name].get("type") if isinstance(configured_parameters[name], dict) else None
            inferred_type = inferred_properties[name].get("type")
            if configured_type != inferred_type:
                type_mismatches.append({"parameter": name, "configured": configured_type, "inferred": inferred_type})
    required_mismatch = sorted(set(configured_required) ^ set(inferred_required)) if isinstance(configured_required, list) else inferred_required

    issues = []
    if inferred_names - configured_names:
        issues.append("missing_parameters_in_tools_yaml")
    if configured_names - inferred_names:
        issues.append("extra_parameters_in_tools_yaml")
    if type_mismatches:
        issues.append("type_mismatch")
    if required_mismatch:
        issues.append("required_mismatch")
    return {
        "tool": tool_name,
        "status": "aligned" if not issues else "warning",
        "issues": issues,
        "configured_parameters": sorted(configured_names),
        "inferred_parameters": sorted(inferred_names),
        "missing_in_tools_yaml": sorted(inferred_names - configured_names),
        "extra_in_tools_yaml": sorted(configured_names - inferred_names),
        "configured_required": configured_required if isinstance(configured_required, list) else [],
        "inferred_required": inferred_required,
        "required_mismatch": required_mismatch,
        "type_mismatches": type_mismatches,
        "injected_parameters": injected,
    }


def _parameter_schema(tool: dict) -> dict:
    '''完全相信 tools.yaml 里的 parameters 和 required'''
    raw_parameters = tool.get("parameters", {})
    if not isinstance(raw_parameters, dict):
        raise ValueError("tool parameters must be an object")
    properties = {}
    for name, definition in raw_parameters.items():
        if not isinstance(definition, dict) or definition.get("type") not in JSON_TYPES:
            raise ValueError(f"invalid parameter schema for {name}")
        properties[name] = dict(definition)
    required = tool.get("required", [])
    if not isinstance(required, list) or not all(name in properties for name in required):
        raise ValueError("required parameters must reference declared properties")
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def get_tools_schema(
    tools_config: str,
    toolset: str,
    outdir: str | None = None,
    schema_source: str = "config",
) -> list[dict]:
    # 限制取值
    if schema_source not in {"config", "inferred", "merged"}:
        raise ValueError("schema_source must be config, inferred, or merged")
    # 取tool.yaml 和 工具列表
    _, config = _load_tools_config(tools_config)
    selected, tool_names = _resolve_toolset(config, toolset)
    # print("selected : ", selected)
    # print("tool_names : ", tool_names)
    # 最终给 LLM 的工具说明
    schema = []
    audits = []
    # 检查工具定义
    for name in tool_names:
        tool = config["tools"].get(name)
        if not isinstance(tool, dict):
            raise ValueError(f"toolset references missing tool: {name}")
        for field in ("module", "function", "description", "returns"):
            if field not in tool:
                raise ValueError(f"tool {name} missing {field}")
        returns = tool["returns"]
        if not isinstance(returns, dict):
            raise ValueError(f"tool {name} returns must be an object")
        audit = _schema_audit(name, tool)
        audits.append(audit)
        if schema_source == "config":
            parameters = _parameter_schema(tool)
        elif schema_source == "inferred":
            parameters, inference = _schema_from_function(tool)
            audit.update(inference)
        else:
            parameters, inference = _schema_from_function(tool, tool.get("parameters", {}))
            audit.update(inference)
        schema.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool["description"],
                    "parameters": parameters,
                    "x-returns": {"type": "object", "properties": returns},
                    "x-schema-source": schema_source,
                },
            }
        )
    # 每个工具包装成 LLM 可读的 function schema，生成一份配置/函数一致性检查报告；如果指定了输出目录，就保存 tools_schema.json、tool_schema_report.json 和 tool_schema_audit.json。
    issue_count = sum(1 for item in audits if item["status"] != "aligned")
    report = {
        "status": "success" if issue_count == 0 else "warning",
        "toolset": selected,
        "tool_count": len(schema),
        "tools": tool_names,
        "schema_source": schema_source,
        "schema_audit_summary": {
            "aligned_tools": len(audits) - issue_count,
            "warning_tools": issue_count,
        },
        "schema_audit": audits,
    }
    if outdir:
        output_dir = Path(outdir)
        write_json(schema, output_dir / "tools_schema.json")
        write_json(report, output_dir / "tool_schema_report.json")
        write_json({"toolset": selected, "schema_source": schema_source, "tools": audits}, output_dir / "tool_schema_audit.json")
    return schema


def _validate_args(args: dict, definition: dict) -> None:
    # 校验
    parameter_schema = _parameter_schema(definition)
    properties = parameter_schema["properties"]
    missing = [name for name in parameter_schema["required"] if name not in args]
    if missing:
        raise ValueError(f"missing required parameters: {', '.join(missing)}")
    unknown = sorted(set(args) - set(properties))
    if unknown:
        raise ValueError(f"unknown parameters: {', '.join(unknown)}")
    for name, value in args.items():
        expected_name = properties[name]["type"]
        expected = JSON_TYPES[expected_name]
        if expected_name in {"integer", "number"} and isinstance(value, bool):
            valid = False
        else:
            valid = isinstance(value, expected)
        if not valid:
            raise ValueError(f"parameter {name} must be {expected_name}")
        if expected_name == "array" and "items" in properties[name]:
            item_type = properties[name]["items"].get("type")
            if item_type in JSON_TYPES and not all(isinstance(item, JSON_TYPES[item_type]) for item in value):
                raise ValueError(f"parameter {name} contains invalid items")


def _parse_json_string(value: str) -> Any:
    return json.loads(value)


def _coerce_value(value: Any, expected_type: str) -> tuple[Any, str | None]:
    # 恢复参数
    if expected_type == "string":
        if isinstance(value, str):
            stripped = value.strip()
            if stripped != value:
                return stripped, "trim_string"
        return value, None
    if expected_type == "integer":
        if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
            return int(value.strip()), "string_to_integer"
        return value, None
    if expected_type == "number":
        if isinstance(value, str):
            stripped = value.strip()
            try:
                number = float(stripped)
            except ValueError:
                return value, None
            if number.is_integer():
                number = int(number)
            return number, "string_to_number"
        return value, None
    if expected_type == "boolean":
        if isinstance(value, str) and value.strip().lower() in {"true", "false", "1", "0", "yes", "no"}:
            return value.strip().lower() in {"true", "1", "yes"}, "string_to_boolean"
        return value, None
    if expected_type in {"array", "object"} and isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("[") or stripped.startswith("{"):
            parsed = _parse_json_string(stripped)
            expected_python = JSON_TYPES[expected_type]
            if isinstance(parsed, expected_python):
                return parsed, f"json_string_to_{expected_type}"
    return value, None


def _recover_tool_call(raw_call: dict, call: dict, definition: dict | None) -> tuple[dict, dict]:
    '''
        1. 工具名前后空白
        " search"   -> "search"
        "search "   -> "search"
        " search "  -> "search"
        "\nsearch"  -> "search"
        "search\n"  -> "search"
        "\tsearch"  -> "search"
        "search\t"  -> "search"
        "\n search\t" -> "search"
        记录：
        {
            "action": "trim_tool_name",
            "before": 原工具名,
            "after": 修复后工具名
        }
        2. 参数名前后空白
        记录：
        {
            "action": "trim_parameter_name",
            "before": 原参数名,
            "after": 修复后参数名
        }
        3. 参数值类型不匹配但可转换的问题
        "10" -> 10
        1 -> "1"
        "true" -> True
        "True" -> True
        " TRUE " -> True
        "1" -> True
        "yes" -> True
        "YES" -> True
        "[1, 2, 3]" -> [1, 2, 3]
        '["a", "b"]' -> ["a", "b"]
        " [] " -> []
        '{"a": 1}' -> {"a": 1}
        '{"query": "python", "limit": 10}' -> {"query": "python", "limit": 10}
        " {} " -> {}
        4. 记录类型转换失败，但不强行修复
        {
            "action": "coercion_failed",
            "parameter": "limit",
            "type": "ValueError",
            "message": "具体错误信息"
        }

    '''
    recovered_call = {"id": call["id"], "name": call["name"].strip(), "args": dict(call["args"])}
    actions = []
    if recovered_call["name"] != call["name"]:
        actions.append({"action": "trim_tool_name", "before": call["name"], "after": recovered_call["name"]})
    if definition is None:
        return recovered_call, {"attempted": False, "recovered": False, "actions": actions}
    parameter_schema = _parameter_schema(definition)
    properties = parameter_schema["properties"]
    normalized_args = {}
    for raw_name, raw_value in recovered_call["args"].items():
        name = raw_name.strip() if isinstance(raw_name, str) else raw_name
        if name != raw_name:
            actions.append({"action": "trim_parameter_name", "before": raw_name, "after": name})
        normalized_args[name] = raw_value
    for name, value in list(normalized_args.items()):
        if name not in properties:
            continue
        expected_type = properties[name]["type"]
        try:
            coerced, action = _coerce_value(value, expected_type)
        except Exception as exc:
            actions.append({"action": "coercion_failed", "parameter": name, "type": type(exc).__name__, "message": str(exc)})
            continue
        if action:
            actions.append({"action": action, "parameter": name, "before": value, "after": coerced})
            normalized_args[name] = coerced
    recovered_call["args"] = normalized_args
    return recovered_call, {"attempted": bool(actions), "recovered": False, "actions": actions}


def _cache_key(name: str, args: dict) -> str:
    # 把工具名和参数打包成 JSON 字符串，对字典 key 排序
    payload = json.dumps({"name": name, "args": args}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    # 计算 SHA-256 哈希， 返回的是一个 64 位十六进制字符串
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _cache_path(cache_dir: Path, cache_key: str) -> Path:
    # 返回 cache_dir/cache_key.json
    return cache_dir / f"{cache_key}.json"


def _read_cache(cache_dir: Path, cache_key: str) -> dict | None:
    # 读取缓存文件
    path = _cache_path(cache_dir, cache_key)
    if not path.is_file():
        return None
    cached = read_json(path)
    # 整个缓存内容必须是字典 "skill_result" 也必须是字典
    if not isinstance(cached, dict) or not isinstance(cached.get("skill_result"), dict):
        return None
    return cached


def _write_cache(cache_dir: Path, cache_key: str, name: str, args: dict, result: dict) -> Path:
    # 创建缓存文件并写入
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _cache_path(cache_dir, cache_key)
    write_json(
        {
            "cache_key": cache_key,
            "name": name,
            "args": args,
            "skill_result": result,
            "created_at": now_iso(),
        },
        path,
    )
    return path


def _tool_cache_enabled(definition: dict) -> bool:
    # 判断是否启用cache
    cache_value = definition.get("cache")
    if cache_value is None:
        return True
    return bool(cache_value)


# The B3 personal scope keeps three advanced features only:
# 1. infer tools_schema from Python function signatures,
# 2. recover simple tool_call formatting/type errors,
# 3. reuse cached tool_call results for identical name + args.
# Batch statistics and schema-description accuracy experiments from the optional
# advanced list are intentionally not exposed in this module.

def _error_result(name: str, args: dict, exc: Exception, latency_ms: float = 0.0) -> dict:
    return make_skill_result(
        name,
        "error",
        args,
        None,
        {"type": type(exc).__name__, "message": str(exc)},
        latency_ms,
    )


def execute_tool_calls(
    tool_calls: list[dict],
    tools_config: str,
    toolset: str | None = None,
    outdir: str | None = None,
    enable_recovery: bool = True,
    enable_cache: bool = True,
    cache_dir: str | None = None,
) -> list[dict]:
    '''
        tool_calls        B4 生成的工具调用列表
        tools_config      tools.yaml 路径
        toolset           当前允许使用的工具集合
        outdir            输出目录
        enable_recovery   是否开启可恢复错误修复
        enable_cache      是否开启缓存
        cache_dir         自定义缓存目录
    '''
    # 读取tool.yaml配置和解析工具集合
    config_path, config = _load_tools_config(tools_config)
    selected, allowed_tools = _resolve_toolset(config, toolset)

    if not isinstance(tool_calls, list):
        raise ValueError("tool_calls must be a list")
    # 从 tools.yaml 读取： settings: data_root: ../data 然后把它解析成绝对路径。
    data_root_setting = config.get("settings", {}).get("data_root", "../data")
    resolved_data_root = resolve_from_file(data_root_setting, config_path)

    tool_messages = [] #  最终返回给 B1 的 ToolMessage 列表
    log_records = [] # 写入 tool_call_log.jsonl 的日志记录

    # 决定缓存目录
    output_dir = Path(outdir) if outdir else None
    cache_root = Path(cache_dir).resolve() if cache_dir else output_dir / "tool_cache" if output_dir else None

    for index, raw_call in enumerate(tool_calls):
        # 设置开始时间、默认call、记录恢复情况、缓存情况
        start_time = perf_counter()
        call = {"id": f"call_{index + 1:03d}", "name": "unknown", "args": {}}
        recovery = {"attempted": False, "recovered": False, "actions": []}
        cache = {"enabled": False, "hit": False, "cache_key": None, "cache_path": None}
        try:
            # 统一调用格式
            call = normalize_tool_call(raw_call, index)
            # 判断原始参数是不是 JSON 字符串
            raw_args = (raw_call.get("function") or {}).get("arguments") if isinstance(raw_call, dict) and "function" in raw_call else raw_call.get("args") if isinstance(raw_call, dict) else None
            # 如果normalize_tool_call() 已经把 JSON 字符串参数解析成 dict 了，记录一次恢复动作
            if isinstance(raw_args, str):
                recovery = {
                    "attempted": True,
                    "recovered": True,
                    "actions": [{"action": "parse_args_json_string"}],
                }
            # 有当工具名在当前 toolset 中，才允许执行。
            name = call["name"]
            args = call["args"]
            definition = config["tools"].get(name) if name in allowed_tools else None

            # 恢复工具名空格错误
            if definition is None and enable_recovery:
                trimmed_name = name.strip() if isinstance(name, str) else name
                if trimmed_name in allowed_tools and trimmed_name in config["tools"]:
                    call, recovery = _recover_tool_call(raw_call, call, config["tools"][trimmed_name])
                    recovery["recovered"] = True
                    name = call["name"]
                    args = call["args"]
                    definition = config["tools"][name]

            if definition is None:
                raise ValueError(f"tool is not available in {selected}: {name}")
            try:
                # required 参数是否缺失，是否出现未知参数，参数类型是否正确，数组元素类型是否正确
                _validate_args(args, definition)
            except Exception:
                if not enable_recovery:
                    raise
                # 尝试修复参数。
                recovered_call, recovery = _recover_tool_call(raw_call, call, definition)
                if not recovery["attempted"]:
                    raise
                # 重新校验，如果恢复后的参数合法，就更新当前 call
                _validate_args(recovered_call["args"], definition)
                call = recovered_call
                name = call["name"]
                args = call["args"]
                recovery["recovered"] = True
            cacheable = bool(enable_cache and cache_root is not None and _tool_cache_enabled(definition))
            if cacheable:
                key = _cache_key(name, args)
                path = _cache_path(cache_root, key)
                cache.update({"enabled": True, "hit": False, "cache_key": key, "cache_path": str(path)})
                cached = _read_cache(cache_root, key)
                # 直接复用历史结果，不再调用真实工具函数。
                if cached is not None:
                    result = dict(cached["skill_result"])
                    result["latency_ms"] = round((perf_counter() - start_time) * 1000, 3)
                    cache["hit"] = True
                else:
                    cache["hit"] = False
            # 调用真实 B2 Skill， 把 tool_call 参数复制成函数调用参数
            if not cache["hit"]:
                function = _load_tool_function(definition)
                kwargs = dict(args)
                signature = inspect.signature(function)
                # 注入内容
                if "data_root" in signature.parameters:
                    kwargs["data_root"] = str(resolved_data_root)
                if "output_dir" in signature.parameters:
                    kwargs["output_dir"] = str(output_dir) if output_dir else None
                # 得到结果
                output = function(**kwargs)
                latency_ms = round((perf_counter() - start_time) * 1000, 3)
                result = make_skill_result(name, "success", args, output, None, latency_ms)
                # 写缓存
                if cacheable and result["status"] == "success":
                    cache_path = _write_cache(cache_root, cache["cache_key"], name, args, result)
                    cache["cache_path"] = str(cache_path)
        except RuntimeError:
            raise
        except Exception as exc:
            # 工具不存在、参数缺失、文件不存在，都可能被包装，B3 不会直接崩掉，而是把错误作为 ToolMessage 返回给 B1/B4。
            latency_ms = round((perf_counter() - start_time) * 1000, 3)
            result = _error_result(call["name"], call["args"], exc, latency_ms)
        # 构造 ToolMessage
        content = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        message = make_tool_message(call["id"], call["name"], content, result["status"])
        tool_messages.append(message)
        log_records.append(
            {
                "timestamp": now_iso(),
                "toolset": selected,
                "tool_call_id": call["id"],
                "name": call["name"],
                "status": result["status"],
                "args": call["args"],
                "skill_result": result,
                "latency_ms": result["latency_ms"],
                "recovery": recovery,
                "cache": cache,
            }
        )
    if outdir:
        write_json(tool_messages, output_dir / "tool_messages.json")
        for record in log_records:
            append_jsonl(record, output_dir / "tool_call_log.jsonl")
    return tool_messages


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate tool schema or execute tool calls.")
    parser.add_argument("--tools_config", required=True)
    parser.add_argument("--toolset", default=None)
    parser.add_argument("--tool_calls")
    parser.add_argument("--schema_source", choices=["config", "inferred", "merged"], default="config")
    parser.add_argument("--disable_recovery", action="store_true")
    parser.add_argument("--disable_cache", action="store_true")
    parser.add_argument("--cache_dir")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--export_schema", action="store_true")
    action.add_argument("--execute", action="store_true")
    parser.add_argument("--outdir", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config_path = resolve_cli_path(args.tools_config)
        outdir = resolve_cli_path(args.outdir)
        if args.export_schema:
            if not args.toolset:
                # 加载tool.yaml为dict
                _, config = _load_tools_config(config_path)
                args.toolset = config.get("default_toolset")
                # print(config, args.toolset)
                # print("config:", config)
                # print("toolset:", args.toolset)
            get_tools_schema(str(config_path), args.toolset, str(outdir), args.schema_source)
            print(outdir / "tools_schema.json")
        elif args.execute:
            if not args.tool_calls:
                raise ValueError("--tool_calls is required with --execute")
            # 读取 payload
            payload = read_json(resolve_cli_path(args.tool_calls))
            # 如果输入文件是完整 AIMessage，就取里面的 tool_calls；如果输入文件本身就是列表，就直接用它。
            tool_calls = payload.get("tool_calls") if isinstance(payload, dict) else payload
            # 调用执行
            execute_tool_calls(
                tool_calls,
                str(config_path),
                args.toolset,
                str(outdir),
                not args.disable_recovery,
                not args.disable_cache,
                str(resolve_cli_path(args.cache_dir)) if args.cache_dir else None,
            )
            print(outdir / "tool_messages.json")
        return 0
    except Exception as exc:
        print(f"fatal: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
