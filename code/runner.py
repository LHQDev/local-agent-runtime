from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from common.io_utils import read_yaml
from common.schemas import make_ai_message, make_error_payload, make_task_execution_result


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _default_expert_config_path() -> Path:
    return _project_root() / "configs" / "expert_models.yaml"


def load_expert_models(config_path: str | Path | None = None) -> dict[str, dict]:
    path = Path(config_path) if config_path else _default_expert_config_path()
    config = read_yaml(path)
    models = config.get("expert_models", {}) if isinstance(config, dict) else {}
    return models if isinstance(models, dict) else {}


def find_expert_model(model_id: str, config_path: str | Path | None = None) -> dict[str, Any]:
    for model_key, entry in load_expert_models(config_path).items():
        if not isinstance(entry, dict):
            continue
        if model_id in {model_key, entry.get("model_id")}:
            return entry
    raise ValueError(f"expert model is not registered: {model_id}")


def _torch_dtype(dtype_name: str | None):
    import torch

    if dtype_name == "float16":
        return torch.float16
    if dtype_name == "bfloat16":
        return torch.bfloat16
    return torch.float32


def _task_prompt(task: dict[str, Any]) -> str:
    args = task.get("args", {})
    if not isinstance(args, dict):
        args = {}
    if isinstance(args.get("instruction"), str):
        return args["instruction"]
    if isinstance(args.get("prompt"), str):
        return args["prompt"]
    if isinstance(args.get("text"), str):
        return f"Task: {task.get('task')}\nText: {args['text']}"
    return f"Task: {task.get('task')}\nArgs: {json.dumps(args, ensure_ascii=False)}"


def run_expert_task(
    task: dict[str, Any],
    config_path: str | Path | None = None,
    max_new_tokens: int = 128,
) -> dict[str, Any]:
    started = time.perf_counter()
    task_id = str(task.get("id") or task.get("task_id") or "task_001")
    task_name = str(task.get("task") or "")
    selected_model = task.get("selected_model")
    selected_tool = task.get("selected_tool")
    dependencies = task.get("dependencies", [])
    if not isinstance(dependencies, list):
        dependencies = []
    dependencies = [str(item) for item in dependencies]

    try:
        if not selected_model:
            raise ValueError("task has no selected_model; run tool execution instead")
        entry = find_expert_model(str(selected_model), config_path)
        if entry.get("backend", "transformers") != "transformers":
            raise ValueError(f"unsupported expert backend: {entry.get('backend')}")

        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        model_path = str(entry["model_name_or_path"])
        tokenizer_path = str(entry.get("tokenizer_name_or_path", model_path))
        tokenizer = AutoTokenizer.from_pretrained(
            tokenizer_path,
            local_files_only=bool(entry.get("local_files_only", True)),
            trust_remote_code=bool(entry.get("trust_remote_code", True)),
        )
        model = AutoModelForCausalLM.from_pretrained(
            model_path,
            local_files_only=bool(entry.get("local_files_only", True)),
            trust_remote_code=bool(entry.get("trust_remote_code", True)),
            torch_dtype=_torch_dtype(entry.get("torch_dtype")),
        )
        if str(entry.get("device_map", "cpu")).lower() == "cuda" and torch.cuda.is_available():
            model = model.to("cuda")

        inputs = tokenizer.apply_chat_template(
            [{"role": "user", "content": _task_prompt(task)}],
            tokenize=True,
            add_generation_prompt=True,
            return_tensors="pt",
            return_dict=True,
        )
        if next(model.parameters()).is_cuda:
            inputs = {key: value.to("cuda") for key, value in inputs.items()}
        with torch.no_grad():
            generated_ids = model.generate(**inputs, max_new_tokens=max_new_tokens, do_sample=False)
        new_tokens = generated_ids[0][inputs["input_ids"].shape[-1] :]
        text = tokenizer.decode(new_tokens, skip_special_tokens=True).strip()

        return make_task_execution_result(
            task_id=task_id,
            task=task_name,
            status="success",
            input_data=task.get("args") if isinstance(task.get("args"), dict) else {},
            output={"text": text},
            selected_tool=selected_tool if isinstance(selected_tool, str) else None,
            selected_model=str(selected_model),
            executor_type="model",
            dependencies=dependencies,
            resources={"resource_id": f"resource-{task_id}", "resource_type": "model_text"},
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )
    except Exception as exc:
        return make_task_execution_result(
            task_id=task_id,
            task=task_name or "unknown_task",
            status="error",
            input_data=task.get("args") if isinstance(task.get("args"), dict) else {},
            output=None,
            error=make_error_payload(exc),
            selected_tool=selected_tool if isinstance(selected_tool, str) else None,
            selected_model=str(selected_model) if selected_model else None,
            executor_type="model",
            dependencies=dependencies,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
        )


def generate_final_response(user_request: str, task_results: list[dict]) -> dict:
    failed = [item for item in task_results if item.get("status") != "success"]
    successful = [item for item in task_results if item.get("status") == "success"]
    if failed:
        failed_ids = ", ".join(str(item.get("task_id")) for item in failed)
        content = f"任务执行未完全成功，失败或跳过的任务包括：{failed_ids}。"
    else:
        final_text = ""
        for item in reversed(successful):
            output = item.get("output") or {}
            if isinstance(output, dict) and isinstance(output.get("text"), str) and output["text"].strip():
                final_text = output["text"].strip()
                break
        if not final_text and successful:
            final_text = json.dumps(successful[-1].get("output", {}), ensure_ascii=False)
        content = final_text or "任务已完成，但没有可展示的文本结果。"
    return make_ai_message(content=content, tool_calls=[])
