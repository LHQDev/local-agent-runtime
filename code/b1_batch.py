from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from time import perf_counter

from common.io_utils import read_json, write_json
from common.logging_utils import now_iso
from common.path_utils import resolve_from_file

# B1 批量任务说明：
# - batch 输入是一个 JSON 数组，每个元素都是一个独立 conversation 的 runtime_input。
# - B1 用线程池并发调度多个 run_agent，每个任务写入自己的 outdir。
# - batch_results.json 只做汇总；每个子任务仍然有自己的 trace/messages/final_answer。

_B4_LOCK = threading.Lock()

# Apply thread-safety patch to generate_ai_message at import time.
# This serializes B4 LLM calls across threads because the local model
# is not thread-safe.  The patch is permanent; when b1_batch is not
# loaded, single-task execution uses the unpatched function directly.
# 验收时可以说明：任务可以并发调度，但本地 B4 模型调用被加锁串行化，
# 避免同一个本地模型在多个线程里同时推理导致不稳定。
import b1_agent_runtime as _b1_module
_original_generate = _b1_module.generate_ai_message


def _locked_generate(*args, **kwargs):
    with _B4_LOCK:
        return _original_generate(*args, **kwargs)


_b1_module.generate_ai_message = _locked_generate


def _run_single_task(
    task_input: dict,
    index: int,
    tools_config: str,
    memory_config: str,
    model_config: str,
    base_outdir: Path,
    llm_mode: str | None,
    batch_input_path: str,
) -> dict:
    """Run a single Agent task with thread-safe B4 calls."""
    # 一个 batch 子任务就是一次普通 run_agent。
    # 它的 conversation_id 决定独立输出目录，方便逐个检查 trace。
    from b1_agent_runtime import run_agent

    conv_id = task_input.get("conversation_id", f"batch_task_{index:03d}")
    task_outdir = base_outdir / conv_id
    task_outdir.mkdir(parents=True, exist_ok=True)

    # Resolve relative paths in task_input before writing, because
    # run_agent resolves paths relative to the input file location.
    adjusted_input = dict(task_input)
    if "system_prompt_path" in adjusted_input:
        adjusted_input["system_prompt_path"] = str(
            resolve_from_file(adjusted_input["system_prompt_path"], batch_input_path)
        )

    temp_input = task_outdir / "_runtime_input.json"
    write_json(adjusted_input, temp_input)

    started = perf_counter()
    try:
        result = run_agent(
            str(temp_input),
            tools_config,
            memory_config,
            model_config,
            str(task_outdir),
            llm_mode,
            raise_on_error=False,
        )
        return {
            "conversation_id": conv_id,
            "status": result["status"],
            "final_answer": result["final_answer"],
            "elapsed_ms": result["elapsed_ms"],
            "error": None,
            "outdir": str(task_outdir),
        }
    except Exception as exc:
        elapsed = round((perf_counter() - started) * 1000, 3)
        return {
            "conversation_id": conv_id,
            "status": "error",
            "final_answer": "",
            "elapsed_ms": elapsed,
            "error": {"type": type(exc).__name__, "message": str(exc)},
            "outdir": str(task_outdir),
        }


def run_batch(
    batch_input_path: str,
    tools_config: str,
    memory_config: str,
    model_config: str,
    outdir: str,
    llm_mode: str | None = None,
    max_workers: int = 1,
) -> dict:
    """Run multiple Agent tasks from a batch input file."""
    # 批量任务主入口：读取数组、提交线程池、收集每个 conversation 的结果。
    # 注意：是否使用工具仍然由各子任务中的 B4 AIMessage.tool_calls 决定。
    started = perf_counter()
    tasks = read_json(batch_input_path)
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("batch input must be a non-empty JSON array")

    base_outdir = Path(outdir).resolve()
    base_outdir.mkdir(parents=True, exist_ok=True)

    results = []
    success_count = 0
    error_count = 0

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {}
        for i, task in enumerate(tasks):
            # 每个 future 对应一个独立 conversation；失败不会阻塞其他任务写结果。
            future = executor.submit(
                _run_single_task,
                task, i, tools_config, memory_config, model_config,
                base_outdir, llm_mode, batch_input_path,
            )
            futures[future] = i

        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            if result["status"] == "success":
                success_count += 1
            else:
                error_count += 1

    results.sort(key=lambda r: next(
        (i for i, t in enumerate(tasks) if t.get("conversation_id") == r["conversation_id"]),
        len(tasks)
    ))

    batch_result = {
        "total": len(tasks),
        "success": success_count,
        "error": error_count,
        "total_elapsed_ms": round((perf_counter() - started) * 1000, 3),
        "results": results,
    }
    # batch_results.json 是课堂演示批量任务的主证据：
    # total/success/error 展示整体情况，results 里给出每个子任务 outdir。
    write_json(batch_result, base_outdir / "batch_results.json")
    return batch_result
