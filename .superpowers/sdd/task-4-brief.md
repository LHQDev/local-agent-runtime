### Task 4: 阶段三 —— 批量任务运行

**Files:**
- Modify: `D:\git\lhq_agent\code\b1_agent_runtime.py` (add `--batch`, `--max_workers` CLI args)
- Create: `D:\git\lhq_agent\code\b1_batch.py`
- Create: `D:\git\lhq_agent\data\b1_adv_batch_input.json`

**Interfaces:**
- Consumes: `run_agent()` with `raise_on_error` parameter
- Produces: `run_batch()`, updated `build_parser()`, updated `main()`

- [ ] **Step 1: 创建 `b1_batch.py`**

```python
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from time import perf_counter

from common.io_utils import read_json, write_json
from common.logging_utils import now_iso


# Global lock for serializing B4 LLM calls across threads
_B4_LOCK = threading.Lock()


def _run_single_task(
    task_input: dict,
    index: int,
    tools_config: str,
    memory_config: str,
    model_config: str,
    base_outdir: Path,
    llm_mode: str | None,
    b4_lock: threading.Lock,
) -> dict:
    """Run a single Agent task in a thread-safe manner.

    B4 calls are serialized via b4_lock because the local model is not thread-safe.
    """
    from b1_agent_runtime import run_agent

    conv_id = task_input.get("conversation_id", f"batch_task_{index:03d}")
    task_outdir = base_outdir / conv_id
    task_outdir.mkdir(parents=True, exist_ok=True)

    # Write task input to a temp file for run_agent
    temp_input = task_outdir / "_runtime_input.json"
    write_json(task_input, temp_input)

    started = perf_counter()
    try:
        # Patch: inject our lock into the B4 proxy
        # run_agent calls generate_ai_message which is the B4 proxy.
        # We monkey-patch it for thread safety.
        import b1_agent_runtime as b1_module

        original_generate = b1_module.generate_ai_message

        def locked_generate(*args, **kwargs):
            with b4_lock:
                return original_generate(*args, **kwargs)

        b1_module.generate_ai_message = locked_generate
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
        finally:
            b1_module.generate_ai_message = original_generate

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
    """Run multiple Agent tasks from a batch input file.

    Args:
        batch_input_path: Path to a JSON array of runtime_input objects.
        tools_config: Path to tools.yaml.
        memory_config: Path to memory.yaml.
        model_config: Path to model.yaml.
        outdir: Base output directory (each task gets a subdirectory).
        llm_mode: LLM mode for all tasks.
        max_workers: Maximum number of concurrent tasks.

    Returns:
        A dict with total, success, error counts and per-task results.
    """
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
            future = executor.submit(
                _run_single_task,
                task, i, tools_config, memory_config, model_config,
                base_outdir, llm_mode, _B4_LOCK,
            )
            futures[future] = i

        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            if result["status"] == "success":
                success_count += 1
            else:
                error_count += 1

    # Sort results by original order
    results.sort(key=lambda r: tasks.index(
        next(t for t in tasks if t.get("conversation_id") == r["conversation_id"])
    ) if any(t.get("conversation_id") == r["conversation_id"] for t in tasks) else 0)

    batch_result = {
        "total": len(tasks),
        "success": success_count,
        "error": error_count,
        "total_elapsed_ms": round((perf_counter() - started) * 1000, 3),
        "results": results,
    }
    write_json(batch_result, base_outdir / "batch_results.json")
    return batch_result
```

- [ ] **Step 2: 更新 `b1_agent_runtime.py` 的 CLI 参数**

在 `build_parser()` 中新增：

```python
    parser.add_argument("--batch", help="Path to batch_input.json for batch mode")
    parser.add_argument("--max_workers", type=int, default=1, help="Max parallel tasks in batch mode (default 1)")
```

在 `main()` 中增加批量分支：

```python
    if args.batch:
        from b1_batch import run_batch
        batch_input = resolve_cli_path(args.batch)
        outdir = resolve_cli_path(args.outdir)
        result = run_batch(
            str(batch_input),
            str(resolve_cli_path(args.tools_config)) if args.tools_config else "",
            str(resolve_cli_path(args.memory_config)) if args.memory_config else "",
            str(resolve_cli_path(args.model_config)) if args.model_config else "",
            str(outdir),
            args.llm_mode,
            args.max_workers,
        )
        print(outdir / "batch_results.json")
        return 0
```

- [ ] **Step 3: 创建批量测试输入文件**

Create `D:\git\lhq_agent\data\b1_adv_batch_input.json`:

```json
[
  {
    "conversation_id": "batch_001",
    "user_input": "计算 (35 + 17) * 2 - 9",
    "system_prompt_path": "../prompts/local_tool_agent.txt",
    "selected_memory_ids": [],
    "use_global_memory": false,
    "toolset": "basic_tools",
    "max_turns": 2,
    "save_memory": "none"
  },
  {
    "conversation_id": "batch_002",
    "user_input": "读取 docs/agent_intro.txt 的前1000字",
    "system_prompt_path": "../prompts/local_tool_agent.txt",
    "selected_memory_ids": [],
    "use_global_memory": false,
    "toolset": "basic_tools",
    "max_turns": 2,
    "save_memory": "none"
  },
  {
    "conversation_id": "batch_003",
    "user_input": "分析 data/tables/results.csv 的基本信息",
    "system_prompt_path": "../prompts/local_tool_agent.txt",
    "selected_memory_ids": [],
    "use_global_memory": false,
    "toolset": "basic_tools",
    "max_turns": 2,
    "save_memory": "none"
  }
]
```

- [ ] **Step 4: 批量模式测试**

```bash
cd D:/git/lhq_agent/code
python b1_agent_runtime.py --batch ../data/b1_adv_batch_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --max_workers 2 --outdir ../outputs/B1_batch_test
```

Expected: 生成 `batch_results.json`，`total=3, success=3, error=0`。每个任务有独立子目录 `batch_001/`, `batch_002/`, `batch_003/`，各有 `turn_1/` 产物。

- [ ] **Step 5: 批量错误处理测试 —— 创建带错误任务的测试**

```bash
cd D:/git/lhq_agent/code
echo '[{"conversation_id":"bad_001","user_input":"test","system_prompt_path":"../prompts/local_tool_agent.txt","selected_memory_ids":[],"use_global_memory":false,"toolset":"nonexistent_toolset","max_turns":1,"save_memory":"none"},{"conversation_id":"good_001","user_input":"计算 1+1","system_prompt_path":"../prompts/local_tool_agent.txt","selected_memory_ids":[],"use_global_memory":false,"toolset":"basic_tools","max_turns":1,"save_memory":"none"}]' > ../outputs/B1_batch_error_test/batch_input.json
python b1_agent_runtime.py --batch ../outputs/B1_batch_error_test/batch_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_batch_error_test
```

Expected: `batch_results.json` 中 `bad_001` 的 status=error，`good_001` 的 status=success。`total=2, success=1, error=1`。

- [ ] **Step 6: Commit**

```bash
cd D:/git/lhq_agent
git add code/b1_agent_runtime.py code/b1_batch.py data/b1_adv_batch_input.json
git commit -m "[B1] feat(adv3): batch task runner with parallel execution and B4 lock"
```

---