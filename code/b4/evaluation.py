from __future__ import annotations

"""B4 批量工具调用评估。

这个文件用于离线评估“模型是否选对工具调用”，不会参与 B1 主运行链路。
输入通常是 data/messages/b4_5batch_tool_call_eval_sample.json 这类 batch 配置。
"""

import json
from pathlib import Path

from common.io_utils import read_json, write_json
from common.logging_utils import now_iso
from common.path_utils import resolve_from_file

from .generation import _safe_id, _schema_text_chars, _tool_names_from_schema
from .service import generate_ai_message


def _batch_messages(system_prompt: str, user_text: str) -> list[dict]:
    """把单条评测 case 的用户文本包装成 messages。"""
    messages = []
    if system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt.strip()})
    messages.append({"role": "user", "content": user_text})
    return messages


def _expected_calls(case: dict) -> list[dict]:
    """读取评测样例中的期望工具调用。"""
    expected = case.get("expected_tool_calls", case.get("expected"))
    if isinstance(expected, dict):
        return [expected]
    if isinstance(expected, list):
        return [item for item in expected if isinstance(item, dict)]
    return []


def _args_match(expected_args: dict, predicted_args: dict, exact: bool) -> bool:
    """比较工具参数是否匹配；exact=False 时允许 predicted 多带参数。"""
    if not isinstance(expected_args, dict) or not isinstance(predicted_args, dict):
        return expected_args == predicted_args
    if exact and expected_args != predicted_args:
        return False
    for key, value in expected_args.items():
        if key not in predicted_args or predicted_args[key] != value:
            return False
    return True


def _match_expected_tool_calls(expected_calls: list[dict], predicted_calls: list[dict], exact_args: bool) -> dict:
    """逐个匹配 expected 和 predicted tool calls，并返回匹配明细。"""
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
    """读取并校验 batch eval 配置。"""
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
    """运行批量工具调用评估，并写出 batch_tool_call_eval_report.json。"""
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
