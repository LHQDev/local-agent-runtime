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
    origin = get_origin(annotation)
    args = get_args(annotation)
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
    if str(origin) in {"typing.Union", "types.UnionType"} or origin.__class__.__name__ == "UnionType":
        non_none = [item for item in args if item is not type(None)]
        return _json_schema_from_annotation(non_none[0]) if non_none else {"type": "string"}
    if origin in {list, tuple, set}:
        schema = {"type": "array"}
        if args:
            schema["items"] = _json_schema_from_annotation(args[0])
        return schema
    if origin is dict:
        return {"type": "object"}
    return {"type": "string"}


def _infer_parameters_from_function(function: Any) -> tuple[dict, list[str], list[str]]:
    signature = inspect.signature(function)
    try:
        type_hints = get_type_hints(function)
    except Exception:
        type_hints = {}
    properties = {}
    required = []
    injected = []
    for name, param in signature.parameters.items():
        if name in INJECTED_PARAMETERS:
            injected.append(name)
            continue
        if param.kind in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}:
            continue
        annotation = type_hints.get(name, param.annotation)
        schema = _json_schema_from_annotation(annotation)
        schema.setdefault("description", f"Inferred from Python parameter `{name}`.")
        if param.default is not inspect.Parameter.empty:
            default = param.default
            if default is not None and isinstance(default, (str, int, float, bool, list, dict)):
                schema["default"] = default
        else:
            required.append(name)
        properties[name] = schema
    return properties, required, injected


def _schema_from_function(definition: dict, configured_parameters: dict | None = None) -> tuple[dict, dict]:
    function = _load_tool_function(definition)
    inferred_properties, inferred_required, injected = _infer_parameters_from_function(function)
    configured_parameters = configured_parameters or {}
    properties = {}
    for name, inferred in inferred_properties.items():
        merged = dict(inferred)
        configured = configured_parameters.get(name)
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
    configured_parameters = definition.get("parameters", {})
    configured_required = definition.get("required", [])
    function = _load_tool_function(definition)
    inferred_properties, inferred_required, injected = _infer_parameters_from_function(function)
    configured_names = set(configured_parameters) if isinstance(configured_parameters, dict) else set()
    inferred_names = set(inferred_properties)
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
    if schema_source not in {"config", "inferred", "merged"}:
        raise ValueError("schema_source must be config, inferred, or merged")
    _, config = _load_tools_config(tools_config)
    selected, tool_names = _resolve_toolset(config, toolset)
    print("selected : ", selected)
    print("tool_names : ", tool_names)
    schema = []
    audits = []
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
    payload = json.dumps({"name": name, "args": args}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _cache_path(cache_dir: Path, cache_key: str) -> Path:
    return cache_dir / f"{cache_key}.json"


def _read_cache(cache_dir: Path, cache_key: str) -> dict | None:
    path = _cache_path(cache_dir, cache_key)
    if not path.is_file():
        return None
    cached = read_json(path)
    if not isinstance(cached, dict) or not isinstance(cached.get("skill_result"), dict):
        return None
    return cached


def _write_cache(cache_dir: Path, cache_key: str, name: str, args: dict, result: dict) -> Path:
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
    cache_value = definition.get("cache")
    if cache_value is None:
        return True
    return bool(cache_value)


def _average(values: list[float]) -> float:
    return round(sum(values) / len(values), 3) if values else 0.0


def _rate(part: int, total: int) -> float:
    return round(part / total, 4) if total else 0.0


def _read_tool_call_log(path: str | Path) -> list[dict]:
    log_path = Path(path)
    if not log_path.is_file():
        raise FileNotFoundError(f"tool call log not found: {log_path}")
    records = []
    with log_path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            record = json.loads(stripped)
            if not isinstance(record, dict):
                raise ValueError(f"tool call log line {line_number} must be an object")
            records.append(record)
    return records


def _short_schema_text(text: str, limit: int = 64) -> str:
    normalized = " ".join(str(text).split())
    return normalized[:limit] if normalized else "Use this tool when appropriate."


def _schema_description_variant(tools_schema: list[dict], profile: str) -> list[dict]:
    variant = deepcopy(tools_schema)
    for item in variant:
        function = item.get("function", {}) if isinstance(item, dict) else {}
        parameters = function.get("parameters", {}) if isinstance(function, dict) else {}
        properties = parameters.get("properties", {}) if isinstance(parameters, dict) else {}
        if profile == "clear":
            continue
        if profile == "concise":
            function["description"] = _short_schema_text(function.get("description", ""), 72)
            for parameter in properties.values():
                if isinstance(parameter, dict):
                    parameter["description"] = _short_schema_text(parameter.get("description", ""), 48)
        elif profile == "ambiguous":
            function["description"] = "Use this tool if it may help answer the user request."
            for parameter in properties.values():
                if isinstance(parameter, dict):
                    parameter["description"] = "Input value."
        else:
            raise ValueError(f"unknown schema variant profile: {profile}")
    return variant


def _expected_tool_call(case: dict) -> dict:
    expected = case.get("expected")
    if not isinstance(expected, dict):
        raise ValueError(f"case {case.get('id')} expected must be an object")
    return {
        "id": expected.get("id") or f"{case.get('id', 'case')}_expected",
        "name": expected.get("name"),
        "args": expected.get("args", {}),
    }


def _prediction_tool_call(raw_prediction: Any, case_id: str, variant_id: str) -> tuple[dict | None, dict | None]:
    try:
        if isinstance(raw_prediction, dict) and "tool_calls" in raw_prediction:
            tool_calls = raw_prediction.get("tool_calls")
            if not isinstance(tool_calls, list) or not tool_calls:
                raise ValueError("prediction must contain at least one tool call")
            raw_prediction = tool_calls[0]
        return normalize_tool_call(raw_prediction, 0), None
    except Exception as exc:
        return None, {
            "case_id": case_id,
            "variant_id": variant_id,
            "type": type(exc).__name__,
            "message": str(exc),
        }


def _args_subset_match(expected_args: dict, predicted_args: dict) -> bool:
    return all(key in predicted_args and predicted_args[key] == value for key, value in expected_args.items())


def _evaluate_schema_accuracy_case(case: dict, variant_id: str) -> dict:
    case_id = str(case.get("id"))
    expected = _expected_tool_call(case)
    predictions = case.get("predictions", {})
    raw_prediction = predictions.get(variant_id) if isinstance(predictions, dict) else None
    predicted, error = _prediction_tool_call(raw_prediction, case_id, variant_id)
    expected_args = expected.get("args", {}) if isinstance(expected.get("args"), dict) else {}
    predicted_args = predicted.get("args", {}) if predicted else {}
    tool_correct = bool(predicted and predicted.get("name") == expected.get("name"))
    required_args_correct = bool(tool_correct and _args_subset_match(expected_args, predicted_args))
    exact_args_correct = bool(required_args_correct and predicted_args == expected_args)
    exact_call_correct = bool(tool_correct and exact_args_correct)
    return {
        "case_id": case_id,
        "user": case.get("user"),
        "variant_id": variant_id,
        "expected": expected,
        "predicted": predicted,
        "parse_error": error,
        "tool_correct": tool_correct,
        "required_args_correct": required_args_correct,
        "exact_args_correct": exact_args_correct,
        "exact_call_correct": exact_call_correct,
    }


def build_schema_accuracy_report(batch: dict, tools_schema: list[dict], outdir: str | None = None) -> dict:
    if not isinstance(batch, dict):
        raise ValueError("schema accuracy batch must be an object")
    variants = batch.get("schema_variants")
    cases = batch.get("cases")
    if not isinstance(variants, list) or not variants:
        raise ValueError("schema accuracy batch must define schema_variants")
    if not isinstance(cases, list) or not cases:
        raise ValueError("schema accuracy batch must define cases")
    output_dir = Path(outdir) if outdir else None
    report_variants = []
    case_results = []
    for variant in variants:
        if not isinstance(variant, dict) or not isinstance(variant.get("id"), str):
            raise ValueError("each schema variant must contain an id")
        variant_id = variant["id"]
        profile = variant.get("profile", variant_id)
        variant_schema = _schema_description_variant(tools_schema, profile)
        if output_dir:
            write_json(variant_schema, output_dir / "schema_variants" / f"{variant_id}_tools_schema.json")
        variant_results = [_evaluate_schema_accuracy_case(case, variant_id) for case in cases]
        case_results.extend(variant_results)
        total = len(variant_results)
        tool_correct = sum(1 for item in variant_results if item["tool_correct"])
        required_args_correct = sum(1 for item in variant_results if item["required_args_correct"])
        exact_call_correct = sum(1 for item in variant_results if item["exact_call_correct"])
        parse_errors = sum(1 for item in variant_results if item["parse_error"] is not None)
        report_variants.append(
            {
                "variant_id": variant_id,
                "profile": profile,
                "description": variant.get("description", ""),
                "total_cases": total,
                "tool_name_accuracy": _rate(tool_correct, total),
                "required_args_accuracy": _rate(required_args_correct, total),
                "exact_call_accuracy": _rate(exact_call_correct, total),
                "parse_error_rate": _rate(parse_errors, total),
                "tool_correct_count": tool_correct,
                "required_args_correct_count": required_args_correct,
                "exact_call_correct_count": exact_call_correct,
                "parse_error_count": parse_errors,
            }
        )
    best_variant = max(report_variants, key=lambda item: (item["exact_call_accuracy"], item["required_args_accuracy"], item["tool_name_accuracy"]))
    report = {
        "generated_at": now_iso(),
        "source": batch.get("source", "fixture_predictions"),
        "metric_definitions": {
            "tool_name_accuracy": "Predicted tool name equals the expected tool name.",
            "required_args_accuracy": "Predicted tool name is correct and all expected arguments match exactly.",
            "exact_call_accuracy": "Predicted tool name is correct and predicted arguments exactly equal expected arguments.",
            "parse_error_rate": "Prediction could not be normalized as an AIMessage/tool call.",
        },
        "summary": {
            "variant_count": len(report_variants),
            "case_count": len(cases),
            "best_variant_id": best_variant["variant_id"],
            "best_exact_call_accuracy": best_variant["exact_call_accuracy"],
        },
        "by_schema_variant": report_variants,
        "case_results": case_results,
    }
    if output_dir:
        write_json(report, output_dir / "schema_accuracy_report.json")
    return report


def build_tool_stats_report(log_records: list[dict], toolset: str | None = None, source: str = "current_run") -> dict:
    if not isinstance(log_records, list):
        raise ValueError("log_records must be a list")
    buckets: dict[str, dict] = {}
    overall_latencies = []
    success_count = 0
    error_count = 0
    cache_enabled_count = 0
    cache_hit_count = 0
    recovered_count = 0
    for record in log_records:
        if not isinstance(record, dict):
            continue
        name = str(record.get("name") or "unknown")
        status = record.get("status")
        latency = record.get("latency_ms")
        cache = record.get("cache") if isinstance(record.get("cache"), dict) else {}
        recovery = record.get("recovery") if isinstance(record.get("recovery"), dict) else {}
        bucket = buckets.setdefault(
            name,
            {
                "tool": name,
                "total_calls": 0,
                "success_count": 0,
                "error_count": 0,
                "latencies": [],
                "cache_enabled_count": 0,
                "cache_hit_count": 0,
                "recovered_count": 0,
            },
        )
        bucket["total_calls"] += 1
        if status == "success":
            bucket["success_count"] += 1
            success_count += 1
        elif status == "error":
            bucket["error_count"] += 1
            error_count += 1
        if isinstance(latency, (int, float)):
            value = float(latency)
            bucket["latencies"].append(value)
            overall_latencies.append(value)
        if cache.get("enabled") is True:
            bucket["cache_enabled_count"] += 1
            cache_enabled_count += 1
        if cache.get("hit") is True:
            bucket["cache_hit_count"] += 1
            cache_hit_count += 1
        if recovery.get("recovered") is True:
            bucket["recovered_count"] += 1
            recovered_count += 1
    total_calls = success_count + error_count
    by_tool = []
    for name in sorted(buckets):
        bucket = buckets[name]
        latencies = bucket.pop("latencies")
        total = bucket["total_calls"]
        bucket.update(
            {
                "failure_rate": _rate(bucket["error_count"], total),
                "avg_latency_ms": _average(latencies),
                "min_latency_ms": round(min(latencies), 3) if latencies else 0.0,
                "max_latency_ms": round(max(latencies), 3) if latencies else 0.0,
                "cache_hit_rate": _rate(bucket["cache_hit_count"], bucket["cache_enabled_count"]),
            }
        )
        by_tool.append(bucket)
    return {
        "generated_at": now_iso(),
        "source": source,
        "toolset": toolset,
        "overall": {
            "total_calls": total_calls,
            "success_count": success_count,
            "error_count": error_count,
            "failure_rate": _rate(error_count, total_calls),
            "avg_latency_ms": _average(overall_latencies),
            "min_latency_ms": round(min(overall_latencies), 3) if overall_latencies else 0.0,
            "max_latency_ms": round(max(overall_latencies), 3) if overall_latencies else 0.0,
            "cache_enabled_count": cache_enabled_count,
            "cache_hit_count": cache_hit_count,
            "cache_hit_rate": _rate(cache_hit_count, cache_enabled_count),
            "recovered_count": recovered_count,
        },
        "by_tool": by_tool,
    }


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
    config_path, config = _load_tools_config(tools_config)
    selected, allowed_tools = _resolve_toolset(config, toolset)
    if not isinstance(tool_calls, list):
        raise ValueError("tool_calls must be a list")
    data_root_setting = config.get("settings", {}).get("data_root", "../data")
    resolved_data_root = resolve_from_file(data_root_setting, config_path)
    tool_messages = []
    log_records = []
    output_dir = Path(outdir) if outdir else None
    cache_root = Path(cache_dir).resolve() if cache_dir else output_dir / "tool_cache" if output_dir else None
    for index, raw_call in enumerate(tool_calls):
        start_time = perf_counter()
        call = {"id": f"call_{index + 1:03d}", "name": "unknown", "args": {}}
        recovery = {"attempted": False, "recovered": False, "actions": []}
        cache = {"enabled": False, "hit": False, "cache_key": None, "cache_path": None}
        try:
            call = normalize_tool_call(raw_call, index)
            raw_args = (raw_call.get("function") or {}).get("arguments") if isinstance(raw_call, dict) and "function" in raw_call else raw_call.get("args") if isinstance(raw_call, dict) else None
            if isinstance(raw_args, str):
                recovery = {
                    "attempted": True,
                    "recovered": True,
                    "actions": [{"action": "parse_args_json_string"}],
                }
            name = call["name"]
            args = call["args"]
            definition = config["tools"].get(name) if name in allowed_tools else None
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
                _validate_args(args, definition)
            except Exception:
                if not enable_recovery:
                    raise
                recovered_call, recovery = _recover_tool_call(raw_call, call, definition)
                if not recovery["attempted"]:
                    raise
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
                if cached is not None:
                    result = dict(cached["skill_result"])
                    result["latency_ms"] = round((perf_counter() - start_time) * 1000, 3)
                    cache["hit"] = True
                else:
                    cache["hit"] = False
            if not cache["hit"]:
                function = _load_tool_function(definition)
                kwargs = dict(args)
                signature = inspect.signature(function)
                if "data_root" in signature.parameters:
                    kwargs["data_root"] = str(resolved_data_root)
                if "output_dir" in signature.parameters:
                    kwargs["output_dir"] = str(output_dir) if output_dir else None
                output = function(**kwargs)
                latency_ms = round((perf_counter() - start_time) * 1000, 3)
                result = make_skill_result(name, "success", args, output, None, latency_ms)
                if cacheable and result["status"] == "success":
                    cache_path = _write_cache(cache_root, cache["cache_key"], name, args, result)
                    cache["cache_path"] = str(cache_path)
        except RuntimeError:
            raise
        except Exception as exc:
            latency_ms = round((perf_counter() - start_time) * 1000, 3)
            result = _error_result(call["name"], call["args"], exc, latency_ms)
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
        stats_report = build_tool_stats_report(log_records, selected, "current_execute_run")
        write_json(stats_report, output_dir / "tool_stats_report.json")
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
    parser.add_argument("--stats_from")
    parser.add_argument("--experiment_batch")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--export_schema", action="store_true")
    action.add_argument("--execute", action="store_true")
    action.add_argument("--stats_report", action="store_true")
    action.add_argument("--schema_experiment", action="store_true")
    parser.add_argument("--outdir", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config_path = resolve_cli_path(args.tools_config)
        outdir = resolve_cli_path(args.outdir)
        if args.export_schema:
            if not args.toolset:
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
            payload = read_json(resolve_cli_path(args.tool_calls))
            tool_calls = payload.get("tool_calls") if isinstance(payload, dict) else payload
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
            print(outdir / "tool_stats_report.json")
        elif args.stats_report:
            log_path = resolve_cli_path(args.stats_from) if args.stats_from else outdir / "tool_call_log.jsonl"
            records = _read_tool_call_log(log_path)
            report = build_tool_stats_report(records, args.toolset, str(log_path))
            write_json(report, outdir / "tool_stats_report.json")
            print(outdir / "tool_stats_report.json")
        else:
            if not args.experiment_batch:
                raise ValueError("--experiment_batch is required with --schema_experiment")
            if not args.toolset:
                _, config = _load_tools_config(config_path)
                args.toolset = config.get("default_toolset")
            tools_schema = get_tools_schema(str(config_path), args.toolset, None, args.schema_source)
            batch = read_json(resolve_cli_path(args.experiment_batch))
            build_schema_accuracy_report(batch, tools_schema, str(outdir))
            print(outdir / "schema_accuracy_report.json")
        return 0
    except Exception as exc:
        print(f"fatal: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
