# B1 进阶功能 实现计划 (Implementation Plan)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在现有 B1 Runtime 代码基础上，逐阶段实现多轮对话、断点续跑、批量任务、历史压缩、Prompt 切换五个进阶功能，同时保证与 B3/B4/B5 的接口和消息格式完全不变。

**Architecture:** 每个阶段在 `b1_agent_runtime.py` 中增量修改。核心思路是将现有的单轮 `run_agent()` 主循环提取为可复用的内部函数 `_run_single_turn()`，然后在外层叠加对话循环、checkpoint、批量调度等能力。阶段三的批量调度拆分到新文件 `b1_batch.py`，阶段四和五的辅助逻辑拆到 `b1_compression.py` 和 `b1_prompt_switch.py`。

**Tech Stack:** Python 3.10+, stdlib (`pathlib`, `json`, `threading`, `concurrent.futures`), PyYAML, transformers (unchanged, B4 only)

## Global Constraints

- B3/B4/B5 的函数签名和返回值结构**完全不修改**
- 消息格式 `{role, content, tool_calls, tool_call_id, name, status}` **不新增顶层字段**
- `common/` 下的文件**不修改**
- `configs/tools.yaml`, `configs/memory.yaml` **不修改**
- `configs/model.yaml` 只读取已有字段，不修改文件
- `skills/` 下的文件**不修改**
- 现有 CLI 参数 `--input`, `--tools_config`, `--memory_config`, `--model_config`, `--llm_mode`, `--outdir` 不删除、不改名
- 所有现有 `runtime_input.json` 文件必须继续正常工作（向后兼容）
- `execution_mode: "fixture"` 模式保持原有行为不变

---

### Task 1: 提取内部函数 `_run_single_turn()` 并重构 `run_agent()`

**背景:** 当前 `run_agent()` 中第 179-261 行的 while 循环是一个完整的单轮 Agent 执行体（初始化 → 主循环 → 输出）。需要将它重构为独立函数，这样多轮对话循环可以复用。

**Files:**
- Modify: `D:\git\lhq_agent\code\b1_agent_runtime.py`

**Interfaces:**
- Produces: `_run_single_turn(user_input: str, messages: list[dict], tool_rounds: int, llm_calls: int, execution_mode: str, runtime: dict, tools_schema: list[dict], tools_file: Path | None, model_file: Path | None, mode: str, output_dir: Path, fixture_data: dict | None, turn_index: int) -> dict`
  - Returns: `{"messages": list[dict], "tool_rounds": int, "llm_calls": int, "turns": list[dict], "final_answer": str, "status": str, "terminal_error": dict | None, "all_tool_messages": list[dict]}`

- [ ] **Step 1: 将主循环提取为 `_run_single_turn()` 函数**

在 `b1_agent_runtime.py` 中，`_fixture_tool_messages` 之后、`run_agent` 之前插入新函数。该函数接收一个 `user_input` 参数（本轮用户输入），以及已经初始化的状态，返回本轮的执行结果。

```python
def _run_single_turn(
    user_input: str,
    messages: list[dict],
    tool_rounds: int,
    llm_calls: int,
    execution_mode: str,
    runtime: dict,
    tools_schema: list[dict],
    tools_file: Path | None,
    model_file: Path | None,
    mode: str,
    output_dir: Path,
    fixture_data: dict | None,
    turn_index: int,
    *,
    raise_on_error: bool = True,
) -> dict:
    """Run a single turn of the Agent loop starting from a HumanMessage.

    Returns a dict with keys: messages, tool_rounds, llm_calls, turns,
    final_answer, status, terminal_error, all_tool_messages.
    """
    messages.append({"role": "user", "content": user_input})
    turns = []
    all_tool_messages = []
    final_answer = ""
    status = "success"
    terminal_error = None

    while True:
        llm_calls += 1
        turn_start = perf_counter()
        if execution_mode == "fixture":
            if llm_calls > len(fixture_data["ai_messages"]):
                raise ValueError("fixture AIMessage sequence ended before a final answer")
            ai_message = deepcopy(fixture_data["ai_messages"][llm_calls - 1])
            llm_status = "success"
            llm_error = None
        else:
            llm_result = generate_ai_message(
                str(model_file),
                messages,
                tools_schema,
                mode,
                str(output_dir / "llm_calls"),
                f"llm_call_{llm_calls:03d}",
            )
            if not isinstance(llm_result, dict) or not isinstance(llm_result.get("ai_message"), dict):
                raise ValueError("B4 result must contain an ai_message object")
            ai_message = llm_result["ai_message"]
            llm_status = llm_result.get("status")
            llm_error = llm_result.get("error")
        messages.append(ai_message)
        turn = {
            "turn_index": llm_calls,
            "ai_message": ai_message,
            "llm_status": llm_status,
            "llm_error": llm_error,
            "tool_messages": [],
            "latency_ms": None,
        }
        if llm_status != "success":
            status = "llm_parse_error"
            terminal_error = {
                "type": "LLMParseError",
                "message": "B4 failed to parse the model output as a valid AIMessage JSON object.",
                "llm_call_index": llm_calls,
                "cause": llm_error,
            }
            turn["latency_ms"] = round((perf_counter() - turn_start) * 1000, 3)
            turns.append(turn)
            break
        tool_calls = ai_message.get("tool_calls", [])
        if not tool_calls:
            final_answer = ai_message["content"]
            print(f"content: {final_answer}")
            turn["latency_ms"] = round((perf_counter() - turn_start) * 1000, 3)
            turns.append(turn)
            break
        if tool_rounds >= runtime["max_turns"]:
            requested = ", ".join(call.get("name", "unknown") for call in tool_calls)
            final_answer = (
                "任务因超过最大工具调用轮次而终止，"
                f"最后一次模型仍请求调用工具：{requested}。"
            )
            status = "max_turns_exceeded"
            terminal_error = {
                "type": "MaxTurnsExceeded",
                "message": final_answer,
                "unexecuted_tool_calls": tool_calls,
            }
            turn["latency_ms"] = round((perf_counter() - turn_start) * 1000, 3)
            turns.append(turn)
            break
        if execution_mode == "fixture":
            tool_messages = _fixture_tool_messages(
                tool_calls,
                fixture_data["tool_messages"],
            )
        else:
            from b3_tool_layer import execute_tool_calls as _b3_execute
            tool_messages = _b3_execute(
                tool_calls,
                str(tools_file),
                runtime["toolset"],
                str(output_dir),
            )
        tool_rounds += 1
        messages.extend(tool_messages)
        all_tool_messages.extend(tool_messages)
        turn["tool_messages"] = tool_messages
        turn["latency_ms"] = round((perf_counter() - turn_start) * 1000, 3)
        turns.append(turn)

    return {
        "messages": messages,
        "tool_rounds": tool_rounds,
        "llm_calls": llm_calls,
        "turns": turns,
        "final_answer": final_answer,
        "status": status,
        "terminal_error": terminal_error,
        "all_tool_messages": all_tool_messages,
    }
```

- [ ] **Step 2: 重构 `run_agent()` 使用 `_run_single_turn()`**

将 `run_agent()` 中原来的 while 循环（第 179-261 行）替换为对 `_run_single_turn()` 的调用。初始化部分（第 127-177 行）保持不变，输出部分（第 263-337 行）改为使用 `_run_single_turn()` 返回的 dict。

```python
def run_agent(
    input_path: str,
    tools_config: str | None,
    memory_config: str | None,
    model_config: str | None,
    outdir: str,
    llm_mode: str | None = None,
    *,
    raise_on_error: bool = True,
) -> dict:
    started = perf_counter()
    input_file = Path(input_path).resolve()
    output_dir = Path(outdir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    runtime = _validate_runtime_input(read_json(input_file))
    print(f"user_input: {runtime['user_input']}")
    execution_mode = runtime["execution_mode"]
    prompt_path = resolve_from_file(runtime["system_prompt_path"], input_file)
    system_prompt = read_text(prompt_path).strip()
    fixture_data = None
    tools_file = memory_file = model_file = None
    tools_schema = []
    mode = ""
    if execution_mode == "fixture":
        fixture_data = _load_fixture_inputs(input_file, runtime)
        selected_memory = fixture_data["selected_memory"]
        tools_schema = fixture_data["tools_schema"]
        mode = "fixture"
    else:
        if not tools_config or not memory_config or not model_config:
            raise ValueError("integrated mode requires tools_config, memory_config, and model_config")
        from b3_tool_layer import execute_tool_calls as _b3_exec, get_tools_schema as _b3_schema
        from b5_memory import load_memory

        tools_file = Path(tools_config).resolve()
        memory_file = Path(memory_config).resolve()
        model_file = Path(model_config).resolve()
        selected_memory = load_memory(
            str(memory_file),
            runtime["selected_memory_ids"],
            runtime["use_global_memory"],
            runtime["user_input"],
            str(output_dir),
        )
        tools_schema = _b3_schema(str(tools_file), runtime["toolset"], str(output_dir))
        mode = llm_mode or _default_llm_mode(model_file)

    memory_context = _memory_context(selected_memory)
    if memory_context:
        system_prompt = f"{system_prompt}\n\n{memory_context}"
    messages: list[dict] = [
        {"role": "system", "content": system_prompt},
    ]
    tool_rounds = 0
    llm_calls = 0
    all_turns: list[dict] = []
    all_tool_messages: list[dict] = []
    final_answer = ""
    status = "success"
    terminal_error = None
    warnings: list[str] = []
    if selected_memory.get("status") in {"partial", "error"}:
        warnings.append("memory selection completed with errors")

    # --- single turn execution ---
    turn_result = _run_single_turn(
        runtime["user_input"],
        messages,
        tool_rounds,
        llm_calls,
        execution_mode,
        runtime,
        tools_schema,
        tools_file,
        model_file,
        mode,
        output_dir,
        fixture_data,
        turn_index=1,
        raise_on_error=raise_on_error,
    )
    messages = turn_result["messages"]
    tool_rounds = turn_result["tool_rounds"]
    llm_calls = turn_result["llm_calls"]
    all_turns = turn_result["turns"]
    all_tool_messages = turn_result["all_tool_messages"]
    final_answer = turn_result["final_answer"]
    status = turn_result["status"]
    terminal_error = turn_result["terminal_error"]

    # --- output ---
    write_json(messages, output_dir / "messages.json")
    if execution_mode == "integrated":
        write_json(all_tool_messages, output_dir / "tool_messages.json")
    write_text(final_answer.strip() + "\n", output_dir / "final_answer.md")
    memory_save_data = {"requested": runtime["save_memory"], "status": "not_requested"}
    if status != "success" and runtime["save_memory"] != "none":
        memory_save_data = {"requested": runtime["save_memory"], "status": "skipped", "reason": status}
    trace = {
        "conversation_id": runtime["conversation_id"],
        "execution_mode": execution_mode,
        "status": status,
        "toolset": runtime["toolset"],
        "max_turns": runtime["max_turns"],
        "tool_rounds_used": tool_rounds,
        "llm_call_count": llm_calls,
        "turns": all_turns,
        "final_answer_path": "final_answer.md",
        "memory_save": memory_save_data,
        "warnings": warnings,
        "error": terminal_error,
    }
    write_json(trace, output_dir / "trace.json")

    saved_memory = None
    if execution_mode == "integrated" and runtime["save_memory"] != "none" and trace["status"] == "success":
        try:
            from b5_memory import save_memory

            saved_memory = save_memory(
                str(memory_file),
                runtime["conversation_id"],
                runtime["save_memory"],
                str(output_dir / "messages.json"),
                str(output_dir / "trace.json"),
                str(output_dir / "final_answer.md"),
                str(output_dir),
            )
            trace["memory_save"] = {"requested": runtime["save_memory"], "status": "success"}
        except Exception as exc:
            trace["memory_save"] = {
                "requested": runtime["save_memory"],
                "status": "error",
                "error": {"type": type(exc).__name__, "message": str(exc)},
            }
            trace["warnings"].append("memory save failed")
            if trace["status"] == "success":
                trace["status"] = "partial"
        write_json(trace, output_dir / "trace.json")

    result = {
        "conversation_id": runtime["conversation_id"],
        "execution_mode": execution_mode,
        "status": trace["status"],
        "final_answer": final_answer,
        "messages_path": str(output_dir / "messages.json"),
        "trace_path": str(output_dir / "trace.json"),
        "final_answer_path": str(output_dir / "final_answer.md"),
        "selected_memory": selected_memory,
        "saved_memory": saved_memory,
        "elapsed_ms": round((perf_counter() - started) * 1000, 3),
    }
    if execution_mode == "integrated":
        append_jsonl(
            {
                "timestamp": now_iso(),
                "conversation_id": runtime["conversation_id"],
                "execution_mode": execution_mode,
                "status": trace["status"],
                "llm_mode": mode,
                "tool_rounds_used": tool_rounds,
                "llm_call_count": llm_calls,
                "elapsed_ms": result["elapsed_ms"],
            },
            output_dir / "runtime_log.jsonl",
        )
    return result
```

注意：`_run_single_turn()` 不再负责写 messages/trace/final_answer 到磁盘（那由外层负责），只返回数据。

- [ ] **Step 3: 更新 import —— `execute_tool_calls` 和 `get_tools_schema` 改为顶层 lazy import**

因为 `_run_single_turn()` 里用了 `execute_tool_calls`，但它只在 integrated 模式下被调用（在 `_run_single_turn` 的 while 循环中），fixture 模式不需要 import。当前代码是在 `run_agent()` 里条件 import 的。`_run_single_turn()` 内仍然保留条件调用——但 import 不需要动，因为 `execute_tool_calls` 作为参数传入的方式不好，保持 `_run_single_turn` 内部的条件分支即可。

实际上，`execute_tool_calls` 的 import 需要放在 `_run_single_turn` 内部的条件分支（和原来一样）。

- [ ] **Step 4: 向后兼容验证 —— 运行现有 mock 模式**

Run:
```bash
cd D:/git/lhq_agent/code
python b1_agent_runtime.py --input ../data/runtime_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_refactor_test
```

Expected: 正常完成，`outputs/B1_refactor_test/messages.json` 存在，包含 `system → user → assistant(tool_calls) → tool → assistant(final)` 序列，状态 `success`。

- [ ] **Step 5: Commit**

```bash
cd D:/git/lhq_agent
git add code/b1_agent_runtime.py
git commit -m "[B1] refactor: extract _run_single_turn() from run_agent()"
```

---

### Task 2: 阶段一 —— 多轮用户输入（批式 + CLI 交互式）

**Files:**
- Modify: `D:\git\lhq_agent\code\b1_agent_runtime.py`
- Create: `D:\git\lhq_agent\data\b1_adv_multi_turn.json`

**Interfaces:**
- Consumes: `_run_single_turn()` from Task 1, `_validate_runtime_input()` (modified)
- Produces: `_run_conversation_loop()` (internal), updated `run_agent()`, updated `build_parser()`

- [ ] **Step 1: 扩展 `_validate_runtime_input()` 支持 `turns` 字段**

在 `_validate_runtime_input` 函数中，现有 integrated 模式校验之后（对 `use_global_memory` 的校验之后），新增对 `turns` 字段的校验：

```python
        # 新增: turns 字段校验
        turns = payload.setdefault("turns", [])
        if not isinstance(turns, list):
            raise ValueError("turns must be a list")
        for i, turn in enumerate(turns):
            if not isinstance(turn, dict):
                raise ValueError(f"turn {i} must be an object")
            if not isinstance(turn.get("user_input"), str) or not turn["user_input"].strip():
                raise ValueError(f"turn {i} user_input must be a non-empty string")
        # 新增: cli_mode 字段校验
        cli_mode = payload.setdefault("cli_mode", False)
        if not isinstance(cli_mode, bool):
            raise ValueError("cli_mode must be boolean")
```

- [ ] **Step 2: 新增 `_run_conversation_loop()` 函数**

在 `b1_agent_runtime.py` 中，`_run_single_turn` 之后插入：

```python
def _run_conversation_loop(
    runtime: dict,
    system_prompt: str,
    messages: list[dict],
    tools_schema: list[dict],
    tools_file: Path | None,
    model_file: Path | None,
    memory_file: Path | None,
    mode: str,
    execution_mode: str,
    output_dir: Path,
    input_file: Path,
    fixture_data: dict | None,
    selected_memory: dict,
    *,
    raise_on_error: bool = True,
) -> dict:
    """Run a multi-turn conversation loop (batch or CLI interactive).

    Returns the full result dict (same shape as run_agent return).
    """
    started = perf_counter()
    conversation_messages = list(messages)  # copy, keep SystemMessage
    all_turns: list[dict] = []
    all_tool_messages: list[dict] = []
    all_final_answers: list[str] = []
    final_status = "success"
    final_error = None
    warnings: list[str] = []
    tool_rounds_total = 0
    llm_calls_total = 0

    if selected_memory.get("status") in {"partial", "error"}:
        warnings.append("memory selection completed with errors")

    # Build turn queue
    turn_inputs: list[dict] = [{"user_input": runtime["user_input"], "source": "initial"}]
    for t in runtime.get("turns", []):
        turn_inputs.append({"user_input": t["user_input"], "source": "batch"})

    turn_index = 1
    current_system_prompt = system_prompt
    # running counters
    llm_calls_before_this_turn = llm_calls_total

    while turn_inputs:
        turn_info = turn_inputs.pop(0)

        turn_outdir = output_dir / f"turn_{turn_index}"
        turn_outdir.mkdir(parents=True, exist_ok=True)

        # Ensure SystemMessage reflects current prompt
        if conversation_messages and conversation_messages[0]["role"] == "system":
            conversation_messages[0]["content"] = current_system_prompt

        llm_calls_before = llm_calls_total
        turn_result = _run_single_turn(
            turn_info["user_input"],
            conversation_messages,
            0,  # tool_rounds reset per turn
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
        all_final_answers.append(turn_result["final_answer"])

        if turn_result["status"] != "success":
            final_status = turn_result["status"]
            final_error = turn_result["terminal_error"]

        # Write per-turn outputs
        write_json(conversation_messages, turn_outdir / "messages.json")
        write_text(turn_result["final_answer"].strip() + "\n", turn_outdir / "final_answer.md")
        turn_trace = {
            "turn_index": turn_index,
            "user_input": turn_info["user_input"],
            "status": turn_result["status"],
            "llm_calls_this_turn": llm_calls_total - llm_calls_before,
            "turns": turn_result["turns"],
            "final_answer": turn_result["final_answer"],
            "error": turn_result["terminal_error"],
        }
        write_json(turn_trace, turn_outdir / "trace.json")

        if turn_result["status"] != "success" and not runtime["cli_mode"]:
            break  # batch mode stops on error; CLI continues

        turn_index += 1

        # --- CLI interactive: read next input if no more pre-defined turns ---
        if runtime["cli_mode"] and not turn_inputs:
            try:
                while True:
                    next_input = input("> ").strip()
                    if not next_input:
                        # empty line = end conversation
                        break
                    if next_input.startswith("/"):
                        # handle commands
                        parts = next_input.split(maxsplit=1)
                        cmd = parts[0].lower()
                        if cmd == "/exit":
                            break
                        elif cmd == "/prompt" and len(parts) > 1:
                            prompt_name = parts[1].strip()
                            prompt_path = f"../prompts/{prompt_name}.txt"
                            try:
                                current_system_prompt = _reload_system_prompt(prompt_path, input_file)
                                print(f"已切换为 {prompt_name}.txt")
                            except Exception as exc:
                                print(f"切换失败: {exc}")
                            # stay in the loop, don't add to turn_inputs
                        else:
                            print(f"未知命令: {next_input} (支持: /exit, /prompt <name>)")
                        continue  # read next input
                    # Normal text → add as a turn
                    turn_inputs.append({"user_input": next_input, "source": "cli"})
                    break
            except (EOFError, KeyboardInterrupt):
                print("\n对话结束。")
                break

    # --- final output ---
    final_answer = all_final_answers[-1] if all_final_answers else ""
    write_json(conversation_messages, output_dir / "messages.json")
    write_text(final_answer.strip() + "\n", output_dir / "final_answer.md")

    trace = {
        "conversation_id": runtime["conversation_id"],
        "execution_mode": execution_mode,
        "status": final_status,
        "toolset": runtime["toolset"],
        "max_turns": runtime["max_turns"],
        "tool_rounds_used": tool_rounds_total,
        "llm_call_count": llm_calls_total,
        "total_turns": turn_index - 1,
        "turns": all_turns,
        "final_answer_path": "final_answer.md",
        "memory_save": {"requested": runtime["save_memory"], "status": "not_requested"},
        "warnings": warnings,
        "error": final_error,
    }
    write_json(trace, output_dir / "trace.json")

    # memory save
    saved_memory = None
    if execution_mode == "integrated" and runtime["save_memory"] != "none" and trace["status"] == "success":
        try:
            from b5_memory import save_memory

            saved_memory = save_memory(
                str(memory_file),
                runtime["conversation_id"],
                runtime["save_memory"],
                str(output_dir / "messages.json"),
                str(output_dir / "trace.json"),
                str(output_dir / "final_answer.md"),
                str(output_dir),
            )
            trace["memory_save"] = {"requested": runtime["save_memory"], "status": "success"}
            write_json(trace, output_dir / "trace.json")
        except Exception as exc:
            trace["memory_save"] = {
                "requested": runtime["save_memory"],
                "status": "error",
                "error": {"type": type(exc).__name__, "message": str(exc)},
            }
            trace["warnings"].append("memory save failed")
            write_json(trace, output_dir / "trace.json")

    return {
        "conversation_id": runtime["conversation_id"],
        "execution_mode": execution_mode,
        "status": trace["status"],
        "final_answer": final_answer,
        "messages_path": str(output_dir / "messages.json"),
        "trace_path": str(output_dir / "trace.json"),
        "final_answer_path": str(output_dir / "final_answer.md"),
        "selected_memory": selected_memory,
        "saved_memory": saved_memory,
        "elapsed_ms": round((perf_counter() - started) * 1000, 3),
    }
```

- [ ] **Step 3: 更新 `run_agent()` 使用 `_run_conversation_loop()`**

将 `run_agent()` 中的单轮调用替换为：

```python
    # 判断是否使用对话循环
    has_multiple_turns = bool(runtime.get("turns")) or runtime.get("cli_mode")
    if has_multiple_turns:
        return _run_conversation_loop(
            runtime=runtime,
            system_prompt=system_prompt,
            messages=messages,
            tools_schema=tools_schema,
            tools_file=tools_file,
            model_file=model_file,
            memory_file=memory_file,
            mode=mode,
            execution_mode=execution_mode,
            output_dir=output_dir,
            input_file=input_file,
            fixture_data=fixture_data,
            selected_memory=selected_memory,
            raise_on_error=raise_on_error,
        )
    else:
        # single-turn: output to turn_1/ subdirectory for consistency
        turn_outdir = output_dir / "turn_1"
        turn_outdir.mkdir(parents=True, exist_ok=True)
        turn_result = _run_single_turn(
            runtime["user_input"], messages, tool_rounds, llm_calls,
            execution_mode, runtime, tools_schema, tools_file, model_file,
            mode, turn_outdir, fixture_data, turn_index=1,
            raise_on_error=raise_on_error,
        )
        # ... rest of single-turn output logic (same as before)
```

- [ ] **Step 4: 更新 `build_parser()` 新增 `--cli` 参数**

```python
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the local Agent message and tool loop.")
    parser.add_argument("--input", required=True)
    parser.add_argument("--tools_config")
    parser.add_argument("--memory_config")
    parser.add_argument("--model_config")
    parser.add_argument("--llm_mode", choices=["mock", "prompt_json"], default=None)
    parser.add_argument("--outdir", required=True)
    parser.add_argument("--cli", action="store_true", help="Enable CLI interactive multi-turn mode")
    return parser
```

- [ ] **Step 5: 更新 `main()` 设置 `cli_mode`**

在 `main()` 中，读取 input 之后、调 `run_agent` 之前，如果 `args.cli` 为 True，将 `runtime_input` 的 `cli_mode` 置为 True：

```python
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        # If --cli flag is set, inject cli_mode into input JSON
        input_path = resolve_cli_path(args.input)
        runtime_payload = read_json(input_path)
        if args.cli:
            runtime_payload["cli_mode"] = True
        # Write back to a temp file or pass directly — better: write to outdir
        outdir = resolve_cli_path(args.outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        temp_input = outdir / "_runtime_input.json"
        write_json(runtime_payload, temp_input)

        result = run_agent(
            str(temp_input),
            str(resolve_cli_path(args.tools_config)) if args.tools_config else None,
            str(resolve_cli_path(args.memory_config)) if args.memory_config else None,
            str(resolve_cli_path(args.model_config)) if args.model_config else None,
            str(outdir),
            args.llm_mode,
        )
        print(result["final_answer_path"])
        return 0
    except Exception as exc:
        print(f"fatal: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
```

- [ ] **Step 6: 创建多轮批式测试输入文件**

Create `D:\git\lhq_agent\data\b1_adv_multi_turn.json`:

```json
{
  "conversation_id": "conv_multi_001",
  "user_input": "帮我阅读 docs/agent_intro.txt，总结三条中文要点。",
  "system_prompt_path": "../prompts/local_tool_agent.txt",
  "selected_memory_ids": [],
  "use_global_memory": false,
  "toolset": "basic_tools",
  "max_turns": 3,
  "save_memory": "none",
  "turns": [
    {"user_input": "刚才你总结的第一条能再详细展开一下吗？"},
    {"user_input": "用 local_file_search 在 data/docs 目录下搜索和'tool'相关的文件。"}
  ]
}
```

- [ ] **Step 7: 向后兼容测试 —— 现有单轮 mock 模式**

```bash
cd D:/git/lhq_agent/code
python b1_agent_runtime.py --input ../data/runtime_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_compat_test_1
```

Expected: `turn_1/messages.json` 存在，内容与之前 flat 结构一致，status=success。

- [ ] **Step 8: 多轮批式测试**

```bash
cd D:/git/lhq_agent/code
python b1_agent_runtime.py --input ../data/b1_adv_multi_turn.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_multi_turn_test
```

Expected: 生成 `turn_1/`, `turn_2/`, `turn_3/` 三个子目录，各有 `messages.json`、`trace.json`、`final_answer.md`。`turn_3/messages.json` 包含前两轮的全部历史。`status=success`。

- [ ] **Step 9: CLI 交互式 smoke test（手工）**

```bash
cd D:/git/lhq_agent/code
echo '{"conversation_id":"conv_cli_001","user_input":"计算 1+1","system_prompt_path":"../prompts/local_tool_agent.txt","selected_memory_ids":[],"use_global_memory":false,"toolset":"basic_tools","max_turns":1,"save_memory":"none"}' > ../outputs/B1_cli_test/_runtime_input.json
python b1_agent_runtime.py --input ../outputs/B1_cli_test/_runtime_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_cli_test --cli
```

Manually: enter a follow-up question, then empty line. Verify the conversation ends and files are written.

- [ ] **Step 10: Commit**

```bash
cd D:/git/lhq_agent
git add code/b1_agent_runtime.py data/b1_adv_multi_turn.json
git commit -m "[B1] feat(adv1): multi-turn conversation via batch turns array and CLI interactive mode"
```

---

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

### Task 5: 阶段四 —— 历史消息压缩

**Files:**
- Create: `D:\git\lhq_agent\code\b1_compression.py`
- Modify: `D:\git\lhq_agent\code\b1_agent_runtime.py` (integrate compression into `_run_conversation_loop`)

**Interfaces:**
- Consumes: `generate_ai_message` (B4 proxy), `read_yaml`
- Produces: `_estimate_tokens()`, `_compress_history()`

- [ ] **Step 1: 创建 `b1_compression.py`**

```python
from __future__ import annotations

import re
from pathlib import Path

from common.io_utils import read_yaml


def _estimate_tokens(messages: list[dict]) -> int:
    """Estimate token count from character count.

    Rough heuristic: Chinese ~1.5 chars/token, English ~4 chars/token.
    """
    total_chars = 0
    for message in messages:
        content = message.get("content", "")
        if not isinstance(content, str):
            continue
        total_chars += len(content)
        # Count tool_calls content too
        for call in message.get("tool_calls", []):
            if isinstance(call, dict):
                total_chars += len(str(call))

    # Count Chinese characters (rough: Unicode range)
    chinese_chars = len(re.findall(r'[一-鿿㐀-䶿]', str(messages)))
    other_chars = max(total_chars - chinese_chars, 0)
    estimated = int(chinese_chars / 1.5 + other_chars / 4)
    return max(estimated, 1)


def _get_max_input_tokens(model_config_path: Path) -> int:
    """Read max_input_tokens from model config, default 4096."""
    config = read_yaml(model_config_path)
    return config.get("context", {}).get("max_input_tokens", 4096)


def _generate_summary(
    messages_to_compress: list[dict],
    model_file: str,
    output_dir: str,
    call_index: int,
) -> str:
    """Ask B4 to generate a summary of compressed messages."""
    summary_prompt = [
        {
            "role": "system",
            "content": (
                "你是一个对话摘要助手。请将以下对话历史压缩为简洁的摘要，"
                "保留关键信息：用户意图、已完成的工具调用及其结果、每轮对话的核心结论。"
                "用中文输出，不超过500字。"
            ),
        },
        {
            "role": "user",
            "content": (
                "请为以下对话生成摘要：\n\n"
                + "\n".join(
                    f"[{m['role']}]: {m.get('content', '')[:500]}"
                    for m in messages_to_compress
                )
            ),
        },
    ]
    from b1_agent_runtime import generate_ai_message

    result = generate_ai_message(
        model_file,
        summary_prompt,
        [],  # no tools for summary
        "mock",  # default to mock; in production this would use real LLM
        output_dir,
        f"compress_summary_{call_index:03d}",
    )
    if result.get("status") == "success":
        return result["ai_message"].get("content", "")
    return "摘要生成失败。"


def _compress_history(
    messages: list[dict],
    max_tokens: int,
    model_file: str,
    output_dir: str,
    compress_call_index: int,
    _keep_recent: int = 6,
) -> list[dict]:
    """Compress old messages into a summary appended to SystemMessage.

    Args:
        messages: Full message list.
        max_tokens: Token limit threshold.
        model_file: Path to model config.
        output_dir: Output directory for artifacts.
        compress_call_index: Running counter for naming summary artifacts.
        _keep_recent: Number of most recent messages to preserve (default 6).

    Returns:
        Compressed message list (same SystemMessage + summary, then recent messages).
    """
    estimated = _estimate_tokens(messages)
    if estimated <= max_tokens:
        return messages  # no compression needed

    # Preserve SystemMessage + last N messages
    system_message = messages[0] if messages and messages[0]["role"] == "system" else None
    preserved = messages[-_keep_recent:] if len(messages) > _keep_recent else messages[1:]
    to_compress = messages[1:-_keep_recent] if len(messages) > _keep_recent else []

    if not to_compress:
        return messages  # nothing to compress

    summary = _generate_summary(to_compress, model_file, output_dir, compress_call_index)

    # Inject summary into SystemMessage
    summary_block = (
        "\n\n## 历史对话摘要\n\n"
        "以下为之前对话轮次的压缩摘要，保留关键信息：\n"
        f"{summary}"
    )
    if system_message:
        system_message["content"] += summary_block
        compressed = [system_message] + preserved
    else:
        compressed = [{"role": "system", "content": summary_block}] + preserved

    return compressed
```

- [ ] **Step 2: 集成压缩到 `_run_conversation_loop()`**

在 `_run_conversation_loop()` 中，在调用 `_run_single_turn()` 之前插入压缩检查：

```python
        # Check if compression is needed before this turn
        if execution_mode == "integrated" and model_file is not None:
            from b1_compression import _compress_history, _get_max_input_tokens

            max_tokens = _get_max_input_tokens(model_file)
            before_len = len(conversation_messages)
            conversation_messages = _compress_history(
                conversation_messages,
                max_tokens,
                str(model_file),
                str(output_dir),
                llm_calls_total + 1,
            )
            if len(conversation_messages) < before_len:
                trace_compress_events.append({
                    "event": "compress",
                    "before_messages": before_len,
                    "after_messages": len(conversation_messages),
                    "at_turn": turn_index,
                    "at_llm_call": llm_calls_total,
                })
```

在 trace 输出的字典中增加 `"compress_events": trace_compress_events`。

- [ ] **Step 3: 压缩 smoke test —— 不超限时不做任何事**

```bash
cd D:/git/lhq_agent/code
python b1_agent_runtime.py --input ../data/runtime_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_compress_test
```

Expected: 正常完成，不触发压缩（因为 mock 模式的消息很短）。`trace.json` 中无 `compress_events`。

- [ ] **Step 4: Commit**

```bash
cd D:/git/lhq_agent
git add code/b1_agent_runtime.py code/b1_compression.py
git commit -m "[B1] feat(adv4): history compression via summary when context exceeds token limit"
```

---

### Task 6: 阶段五 —— System Prompt 模板切换

**Files:**
- Create: `D:\git\lhq_agent\prompts\brief_agent.txt`
- Modify: `D:\git\lhq_agent\code\b1_agent_runtime.py`

**Interfaces:**
- Consumes: `_run_conversation_loop()` from Task 2, `read_text`
- Produces: `_check_prompt_switch()`, `_reload_system_prompt()`, updated CLI input handling

- [ ] **Step 1: 创建 `prompts/brief_agent.txt`**

Create `D:\git\lhq_agent\prompts\brief_agent.txt`:

```
You are a concise assistant. Answer in one sentence, no explanations. Use tools only when absolutely necessary.
```

- [ ] **Step 2: 新增 prompt switch 相关函数**

在 `b1_agent_runtime.py` 中，`_default_llm_mode` 之后插入：

```python
def _reload_system_prompt(prompt_path: str, input_file: Path) -> str:
    """Read a system prompt template from file."""
    resolved = resolve_from_file(prompt_path, input_file)
    return read_text(resolved).strip()


def _check_prompt_switch(
    current_turn: int,
    switches: list[dict],
    input_file: Path,
) -> str | None:
    """Check if a prompt switch is scheduled for this turn.

    Args:
        current_turn: Current user turn index (1-based).
        switches: List of {"after_user_turn": int, "prompt_path": str}.
        input_file: Path to the runtime_input.json for relative path resolution.

    Returns:
        New system prompt string if a switch occurred, None otherwise.
    """
    for switch in switches:
        if switch.get("after_user_turn") == current_turn - 1:
            return _reload_system_prompt(switch["prompt_path"], input_file)
    return None
```

- [ ] **Step 3: 扩展 `_validate_runtime_input()` 支持 `prompt_switches`**

在 integrated 模式校验部分：

```python
        prompt_switches = payload.setdefault("prompt_switches", [])
        if not isinstance(prompt_switches, list):
            raise ValueError("prompt_switches must be a list")
        for i, sw in enumerate(prompt_switches):
            if not isinstance(sw, dict):
                raise ValueError(f"prompt_switch {i} must be an object")
            if not isinstance(sw.get("after_user_turn"), int) or sw["after_user_turn"] < 0:
                raise ValueError(f"prompt_switch {i} after_user_turn must be a non-negative integer")
            if not isinstance(sw.get("prompt_path"), str) or not sw["prompt_path"]:
                raise ValueError(f"prompt_switch {i} prompt_path must be a non-empty string")
```

- [ ] **Step 4: 集成到 `_run_conversation_loop()`**

在每轮开始时（`_run_single_turn` 调用之前），检查是否需要切换 prompt：

```python
        # Check prompt switch
        prompt_switches = runtime.get("prompt_switches", [])
        if prompt_switches:
            new_prompt = _check_prompt_switch(turn_index, prompt_switches, input_file)
            if new_prompt:
                current_system_prompt = new_prompt
                print(f"prompt switched at turn {turn_index}")
                trace_prompt_events.append({
                    "event": "prompt_switch",
                    "at_turn": turn_index,
                    "new_prompt": runtime["system_prompt_path"],
                })
```

- [ ] **Step 5: CLI 交互式 `/prompt` 命令**

在 `_run_conversation_loop()` 的 CLI 交互循环中（处理 `/` 命令的部分）：

```python
                    if next_input.startswith("/"):
                        parts = next_input.split(maxsplit=1)
                        cmd = parts[0].lower()
                        if cmd == "/exit":
                            turn_inputs = []
                            break
                        elif cmd == "/prompt" and len(parts) > 1:
                            prompt_name = parts[1].strip()
                            prompt_path = f"../prompts/{prompt_name}.txt"
                            try:
                                current_system_prompt = _reload_system_prompt(prompt_path, input_file)
                                print(f"已切换为 {prompt_name}.txt")
                            except Exception as exc:
                                print(f"切换失败: {exc}")
                            continue
                        else:
                            print(f"未知命令: {next_input} (支持: /exit, /prompt <name>)")
                            continue
```

- [ ] **Step 6: 创建 prompt switch 测试输入**

Create `D:\git\lhq_agent\data\b1_adv_prompt_switch.json`:

```json
{
  "conversation_id": "conv_switch_001",
  "user_input": "帮我用 calculator 算一下 256 * 128 的结果。",
  "system_prompt_path": "../prompts/local_tool_agent.txt",
  "selected_memory_ids": [],
  "use_global_memory": false,
  "toolset": "basic_tools",
  "max_turns": 2,
  "save_memory": "none",
  "turns": [
    {"user_input": "刚才的结果再除以 8 是多少？"}
  ],
  "prompt_switches": [
    {"after_user_turn": 1, "prompt_path": "../prompts/brief_agent.txt"}
  ]
}
```

- [ ] **Step 7: Prompt switch 测试**

```bash
cd D:/git/lhq_agent/code
python b1_agent_runtime.py --input ../data/b1_adv_prompt_switch.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_prompt_switch_test
```

Expected: `turn_1` 正常。`trace.json` 中应有 `prompt_switch` 事件。`turn_2` 使用 `brief_agent.txt`。

- [ ] **Step 8: Commit**

```bash
cd D:/git/lhq_agent
git add code/b1_agent_runtime.py prompts/brief_agent.txt data/b1_adv_prompt_switch.json
git commit -m "[B1] feat(adv5): system prompt switching via plan (prompt_switches) and CLI (/prompt command)"
```

---

### Task 7: 端到端回归测试

- [ ] **Step 1: 全部现有输入文件回归**

```bash
cd D:/git/lhq_agent/code
python run_full_demo.py --input ../data/runtime_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/full_demo_regression
python b1_agent_runtime.py --input ../data/b1_fixtures/b1_fixture_input.json --outdir ../outputs/B1_fixture_regression
```

Expected: 两个都正常完成，产物与之前一致。

- [ ] **Step 2: 检查 git diff 范围**

```bash
cd D:/git/lhq_agent
git diff --stat master
```

Expected: 只有 `code/b1_agent_runtime.py`, `code/b1_batch.py`, `code/b1_compression.py`, `prompts/brief_agent.txt`, `data/b1_adv_*.json`。**不应出现** `code/b3_tool_layer.py`, `code/b4_local_agent_llm.py`, `code/b5_memory.py`, `code/common/`, `configs/`。

- [ ] **Step 3: Commit final**

```bash
cd D:/git/lhq_agent
git add -A
git commit -m "[B1] test: end-to-end regression tests pass for all 5 advanced features"
```
