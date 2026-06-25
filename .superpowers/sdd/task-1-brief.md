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