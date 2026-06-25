### Task 3: 阶段二 —— 断点续跑

**Files:**
- Modify: `D:\git\lhq_agent\code\b1_agent_runtime.py`

**Interfaces:**
- Consumes: `_run_conversation_loop()` from Task 2
- Produces: `_save_checkpoint()`, `_load_checkpoint()`, `_remove_checkpoint()`

- [ ] **Step 1: 新增 checkpoint 辅助函数**

在 `b1_agent_runtime.py` 中，`_default_llm_mode()` 之后插入：

```python
def _checkpoint_path(output_dir: Path) -> Path:
    return output_dir / "checkpoint.json"


def _save_checkpoint(
    messages: list[dict],
    tool_rounds: int,
    llm_calls: int,
    runtime: dict,
    turn_index: int,
    tools_schema: list[dict],
    selected_memory: dict,
    execution_mode: str,
    output_dir: Path,
) -> Path:
    """Save current Agent state to checkpoint.json."""
    checkpoint = {
        "conversation_id": runtime["conversation_id"],
        "execution_mode": execution_mode,
        "messages": messages,
        "tool_rounds": tool_rounds,
        "llm_calls": llm_calls,
        "turn_index": turn_index,
        "tools_schema": tools_schema,
        "selected_memory": selected_memory,
        "runtime_input": runtime,
        "saved_at": now_iso(),
    }
    path = _checkpoint_path(output_dir)
    write_json(checkpoint, path)
    print(f"checkpoint saved: {path}")
    return path


def _load_checkpoint(output_dir: Path) -> dict | None:
    """Load checkpoint if it exists, otherwise return None."""
    path = _checkpoint_path(output_dir)
    if not path.is_file():
        return None
    checkpoint = read_json(path)
    required_keys = {"messages", "tool_rounds", "llm_calls", "turn_index", "tools_schema", "selected_memory", "runtime_input"}
    if not all(key in checkpoint for key in required_keys):
        print(f"checkpoint corrupted, ignoring: {path}")
        return None
    print(f"checkpoint loaded: {path} (turn {checkpoint['turn_index']}, llm_calls={checkpoint['llm_calls']})")
    return checkpoint


def _remove_checkpoint(output_dir: Path) -> None:
    path = _checkpoint_path(output_dir)
    if path.is_file():
        path.unlink()
        print(f"checkpoint removed: {path}")
```

- [ ] **Step 2: 新增 `resume` 字段校验**

在 `_validate_runtime_input()` 中，integrated 模式校验部分新增：

```python
        payload.setdefault("resume", False)
        if not isinstance(payload["resume"], bool):
            raise ValueError("resume must be boolean")
```

- [ ] **Step 3: 更新 `_run_conversation_loop()` 支持 checkpoint**

在 `_run_conversation_loop()` 开头（初始化之后），增加 checkpoint 恢复逻辑：

```python
    # Checkpoint resume
    checkpoint = None
    if runtime.get("resume") or runtime.get("cli_mode"):
        checkpoint = _load_checkpoint(output_dir)
        if checkpoint and not runtime.get("resume") and runtime.get("cli_mode"):
            # CLI mode: ask user
            answer = input("检测到上次存档，是否从中恢复？(y/n): ").strip().lower()
            if answer not in ("y", "yes"):
                checkpoint = None
                print("从头开始运行。")
            else:
                print("从存档恢复...")

    if checkpoint:
        conversation_messages = checkpoint["messages"]
        tool_rounds_total = checkpoint["tool_rounds"]
        llm_calls_total = checkpoint["llm_calls"]
        turn_index = checkpoint["turn_index"]
        tools_schema = checkpoint["tools_schema"]
        selected_memory = checkpoint["selected_memory"]
        execution_mode = checkpoint["execution_mode"]
        # Build turn_inputs from remaining turns (skip completed ones)
        all_turn_inputs = [{"user_input": runtime["user_input"], "source": "initial"}]
        for t in runtime.get("turns", []):
            all_turn_inputs.append({"user_input": t["user_input"], "source": "batch"})
        turn_inputs = all_turn_inputs[turn_index - 1:]  # skip completed
        # Extract SystemMessage content from restored messages
        if conversation_messages and conversation_messages[0]["role"] == "system":
            current_system_prompt = conversation_messages[0]["content"]
    else:
        # Normal init path — same as current run_agent code
        # (memory load, tools_schema setup, etc. from lines 143-160 of original)
```

在主循环中，每次 B4 调用前和工具执行后保存 checkpoint：

B4 调用前（在 `_run_single_turn` 的 while 循环中，调 `generate_ai_message` 之前）：
```python
            _save_checkpoint(
                messages, tool_rounds, llm_calls, runtime, turn_index,
                tools_schema, selected_memory, execution_mode, output_dir,
            )
```

工具执行后（在 `tool_messages = execute_tool_calls(...)` 之后）：
```python
            _save_checkpoint(
                messages, tool_rounds, llm_calls, runtime, turn_index,
                tools_schema, selected_memory, execution_mode, output_dir,
            )
```

正常结束（final_answer 产生后）调用 `_remove_checkpoint(output_dir)` 清理。

- [ ] **Step 4: 单步 checkpoint 注入 —— `_run_single_turn()` 中加 checkpoint hook**

由于 `_run_single_turn` 是纯函数（只操作内存中的 messages），checkpoint 的保存由 `_run_conversation_loop()` 在每一轮调用 `_run_single_turn` 前后处理。简化实现：**在 `_run_conversation_loop` 中，每轮之前存一次 checkpoint，每轮之后也存一次**。如果 `_run_single_turn` 中途崩溃，checkpoint 保留了上一轮完成时的状态；下次恢复时，从上一轮中断处重跑。

在 `_run_conversation_loop` 的主循环中：

```python
    while turn_inputs:
        turn_info = turn_inputs[0]  # peek

        # Save checkpoint before this turn
        if execution_mode == "integrated":
            _save_checkpoint(
                conversation_messages, tool_rounds_total, llm_calls_total,
                runtime, turn_index, tools_schema, selected_memory,
                execution_mode, output_dir,
            )

        turn_outdir = output_dir / f"turn_{turn_index}"
        turn_outdir.mkdir(parents=True, exist_ok=True)
        # (existing turn execution code from Task 2)
        turn_result = _run_single_turn(
            turn_info["user_input"],
            conversation_messages,
            0,
            llm_calls_total,
            execution_mode,
            runtime,
            tools_schema,
            tools_file,
            model_file,
            mode,
            turn_outdir,
            fixture_data,
            turn_index,
            raise_on_error=raise_on_error,
        )
        conversation_messages = turn_result["messages"]
        llm_calls_total = turn_result["llm_calls"]
        all_turns.extend(turn_result["turns"])
        all_tool_messages.extend(turn_result["all_tool_messages"])
        turn_inputs.pop(0)  # consume after success
        turn_index += 1

    # All turns complete - remove checkpoint
    if execution_mode == "integrated":
        _remove_checkpoint(output_dir)
```

- [ ] **Step 5: 向后兼容测试**

```bash
cd D:/git/lhq_agent/code
python b1_agent_runtime.py --input ../data/runtime_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_checkpoint_compat
```

Expected: 正常完成，不生成 checkpoint.json（因为单轮无 turns）。

- [ ] **Step 6: 多轮 checkpoint 测试**

```bash
cd D:/git/lhq_agent/code
python b1_agent_runtime.py --input ../data/b1_adv_multi_turn.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_checkpoint_test
```

Expected: 正常完成，不残留 checkpoint.json。手工在运行中途 Ctrl+C 终止，验证 checkpoint.json 存在，然后设置 `"resume": true` 重新运行：

```bash
# Manually edit ../data/b1_adv_multi_turn.json to add "resume": true
python b1_agent_runtime.py --input ../data/b1_adv_multi_turn.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_checkpoint_test
```

Expected: 从上次中断处继续，只生成剩余轮次的 turn_N/ 目录。

- [ ] **Step 7: Commit**

```bash
cd D:/git/lhq_agent
git add code/b1_agent_runtime.py
git commit -m "[B1] feat(adv2): checkpoint/resume for multi-turn conversations"
```

---