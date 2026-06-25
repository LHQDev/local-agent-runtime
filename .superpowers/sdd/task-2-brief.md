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