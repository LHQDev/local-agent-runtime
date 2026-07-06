from __future__ import annotations

import argparse
import sys
from copy import deepcopy
from pathlib import Path
from time import perf_counter

from common.io_utils import append_jsonl, read_json, read_text, read_yaml, write_json, write_text
from common.logging_utils import now_iso
from common.path_utils import resolve_cli_path, resolve_from_file
from common.schemas import validate_ai_message


def _validate_runtime_input(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("runtime_input.json must contain an object")
    execution_mode = payload.setdefault("execution_mode", "integrated")
    if execution_mode not in {"integrated", "fixture"}:
        raise ValueError("execution_mode must be integrated or fixture")
    required = ["conversation_id", "user_input", "system_prompt_path", "toolset", "max_turns", "save_memory"]
    missing = [field for field in required if field not in payload]
    if missing:
        raise ValueError(f"runtime input missing: {', '.join(missing)}")
    if not isinstance(payload["conversation_id"], str) or not payload["conversation_id"]:
        raise ValueError("conversation_id must be a non-empty string")
    if not isinstance(payload["user_input"], str) or not payload["user_input"].strip():
        raise ValueError("user_input must be a non-empty string")
    if not isinstance(payload["max_turns"], int) or isinstance(payload["max_turns"], bool) or payload["max_turns"] < 1:
        raise ValueError("max_turns must be a positive integer")
    if payload["save_memory"] not in {"none", "conversation", "global"}:
        raise ValueError("save_memory must be none, conversation, or global")
    if execution_mode == "fixture":
        fixtures = payload.get("fixtures")
        if not isinstance(fixtures, dict):
            raise ValueError("fixture mode requires a fixtures object")
        required_fixtures = [
            "selected_memory_path",
            "tools_schema_path",
            "ai_messages_path",
            "tool_messages_path",
        ]
        missing_fixtures = [field for field in required_fixtures if not isinstance(fixtures.get(field), str)]
        if missing_fixtures:
            raise ValueError(f"fixtures missing paths: {', '.join(missing_fixtures)}")
        if payload["save_memory"] != "none":
            raise ValueError("fixture mode requires save_memory=none")
    else:
        selected_ids = payload.setdefault("selected_memory_ids", [])
        if not isinstance(selected_ids, list) or not all(isinstance(item, str) for item in selected_ids):
            raise ValueError("selected_memory_ids must be a list of strings")
        payload.setdefault("use_global_memory", False)
        if not isinstance(payload["use_global_memory"], bool):
            raise ValueError("use_global_memory must be boolean")
        # 组员新增: memory retrieval 字段默认值
        payload.setdefault("memory_retrieval_mode", "manual")
        if payload["memory_retrieval_mode"] not in {"manual", "keyword", "vector"}:
            raise ValueError("memory_retrieval_mode must be manual, keyword, or vector")
        payload.setdefault("memory_top_k", 5)
        if not isinstance(payload["memory_top_k"], int) or isinstance(payload["memory_top_k"], bool) or payload["memory_top_k"] < 1:
            raise ValueError("memory_top_k must be a positive integer")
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
    # 新增: resume 字段校验
    payload.setdefault("resume", False)
    if not isinstance(payload["resume"], bool):
        raise ValueError("resume must be boolean")
    # cys add
    payload.setdefault("planning", "none")
    if payload["planning"] not in {"none", "plan_and_execute"}:
        raise ValueError("planning must be none or plan_and_execute")
    payload.setdefault("schema_passing", "prompt_injection")
    if payload["schema_passing"] not in {"prompt_injection", "native_tools"}:
        raise ValueError("schema_passing must be prompt_injection or native_tools")
    # 新增: prompt_switches 字段校验
    prompt_switches = payload.setdefault("prompt_switches", [])
    if not isinstance(prompt_switches, list):
        raise ValueError("prompt_switches must be a list")
    for i, sw in enumerate(prompt_switches):
        if not isinstance(sw, dict):
            raise ValueError(f"prompt_switch {i} must be an object")
        if not isinstance(sw.get("after_user_turn"), int) or isinstance(sw["after_user_turn"], bool) or sw["after_user_turn"] < 0:
            raise ValueError(f"prompt_switch {i} after_user_turn must be a non-negative integer")
        if not isinstance(sw.get("prompt_path"), str) or not sw["prompt_path"]:
            raise ValueError(f"prompt_switch {i} prompt_path must be a non-empty string")
    return payload


def _memory_context(selected_memory: dict) -> str:
    sections = []
    for document in selected_memory.get("selected_memory_docs", []):
        sections.append(
            f'<memory id="{document["memory_id"]}" type="{document["memory_type"]}">\n'
            f'{document["content"].strip()}\n</memory>'
        )
    return "\n\n".join(sections)


def _compose_system_prompt(base_prompt: str, memory_context: str = "", history_summary: str = "") -> str:
    parts = [base_prompt.strip()]
    if memory_context.strip():
        parts.append(memory_context.strip())
    if history_summary.strip():
        parts.append(history_summary.strip())
    return "\n\n".join(part for part in parts if part)


def _default_llm_mode(model_config: Path) -> str:
    config = read_yaml(model_config)
    return config.get("runtime", {}).get("default_mode", "mock")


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
    stage: str = "before_llm",
    extra_state: dict | None = None,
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
        "stage": stage,
        "saved_at": now_iso(),
    }
    if extra_state:
        checkpoint.update(extra_state)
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


def generate_ai_message(*args, **kwargs) -> dict:
    """Lazy B4 proxy retained as the integrated-mode injection point."""
    from b4_local_agent_llm import generate_ai_message as b4_generate_ai_message

    return b4_generate_ai_message(*args, **kwargs)


def _load_fixture_inputs(input_file: Path, runtime: dict) -> dict:
    fixtures = runtime["fixtures"]
    selected_memory = read_json(resolve_from_file(fixtures["selected_memory_path"], input_file))
    tools_schema = read_json(resolve_from_file(fixtures["tools_schema_path"], input_file))
    ai_messages = read_json(resolve_from_file(fixtures["ai_messages_path"], input_file))
    tool_messages = read_json(resolve_from_file(fixtures["tool_messages_path"], input_file))
    if not isinstance(selected_memory, dict):
        raise ValueError("preset memory must be a JSON object")
    if not isinstance(tools_schema, list):
        raise ValueError("preset tools_schema must be a JSON array")
    if not isinstance(ai_messages, list) or not ai_messages:
        raise ValueError("preset AI messages must be a non-empty JSON array")
    if not isinstance(tool_messages, dict):
        raise ValueError("preset ToolMessages must be an object keyed by tool_call_id")
    for message in ai_messages:
        validate_ai_message(message)
    return {
        "selected_memory": selected_memory,
        "tools_schema": tools_schema,
        "ai_messages": ai_messages,
        "tool_messages": tool_messages,
    }


def _fixture_tool_messages(tool_calls: list[dict], preset_messages: dict) -> list[dict]:
    results = []
    for call in tool_calls:
        call_id = call.get("id")
        message = deepcopy(preset_messages.get(call_id))
        if not isinstance(message, dict):
            raise ValueError(f"fixture ToolMessage does not exist for tool_call_id: {call_id}")
        if message.get("role") != "tool" or message.get("tool_call_id") != call_id:
            raise ValueError(f"invalid fixture ToolMessage for tool_call_id: {call_id}")
        if message.get("name") != call.get("name"):
            raise ValueError(f"fixture ToolMessage name does not match call: {call_id}")
        results.append(message)
    return results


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
    append_user: bool = True,
    before_llm_callback=None,
    checkpoint_callback=None,
) -> dict:
    """Run a single turn of the Agent loop starting from a HumanMessage.

    Returns a dict with keys: messages, tool_rounds, llm_calls, turns,
    final_answer, status, terminal_error, all_tool_messages.
    """
    if append_user:
        messages.append({"role": "user", "content": user_input})
    turns = []
    all_tool_messages = []
    final_answer = ""
    status = "success"
    terminal_error = None

    while True:
        if before_llm_callback:
            callback_result = before_llm_callback(messages, llm_calls, tool_rounds)
            if isinstance(callback_result, dict):
                messages = callback_result.get("messages", messages)
                llm_calls += callback_result.get("llm_calls_added", 0)
            elif isinstance(callback_result, list):
                messages = callback_result
        if checkpoint_callback:
            checkpoint_callback(messages, tool_rounds, llm_calls, "before_llm")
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
                planning=runtime.get("planning", "none"),
                schema_passing=runtime.get("schema_passing", "prompt_injection"),
                tools_config=str(tools_file) if tools_file else None,
                toolset=runtime.get("toolset"),
                expert_config_path=str(model_file.parent / "expert_models.yaml") if model_file else None,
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
        if checkpoint_callback:
            checkpoint_callback(messages, tool_rounds, llm_calls, "after_tool")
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


def _run_conversation_loop(
    runtime: dict,
    system_prompt: str,
    memory_context: str,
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
    trace_compress_events: list[dict] = []
    trace_prompt_events: list[dict] = []
    history_summary = ""
    current_prompt_base = system_prompt
    current_system_prompt = _compose_system_prompt(current_prompt_base, memory_context, history_summary)
    resume_without_user_append = False

    if selected_memory.get("status") in {"partial", "error"}:
        warnings.append("memory selection completed with errors")

    # Checkpoint resume
    checkpoint = None
    if runtime.get("resume") or runtime.get("cli_mode"):
        checkpoint = _load_checkpoint(output_dir)
        if checkpoint and not runtime.get("resume") and runtime.get("cli_mode"):
            # CLI mode: ask user whether to resume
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
        current_prompt_base = checkpoint.get("current_prompt_base", current_prompt_base)
        memory_context = checkpoint.get("memory_context", memory_context)
        history_summary = checkpoint.get("history_summary", history_summary)
        resume_without_user_append = True
        # Build turn_inputs from remaining turns (skip completed ones)
        all_turn_inputs = [{"user_input": runtime["user_input"], "source": "initial"}]
        for t in runtime.get("turns", []):
            all_turn_inputs.append({"user_input": t["user_input"], "source": "batch"})
        turn_inputs = all_turn_inputs[turn_index - 1:]  # skip completed turns
        # Extract SystemMessage content from restored messages
        if conversation_messages and conversation_messages[0]["role"] == "system":
            current_system_prompt = conversation_messages[0]["content"]

    # Build turn queue (only if not resumed from checkpoint)
    if not checkpoint:
        turn_inputs: list[dict] = [{"user_input": runtime["user_input"], "source": "initial"}]
        for t in runtime.get("turns", []):
            turn_inputs.append({"user_input": t["user_input"], "source": "batch"})

        turn_index = 1
        current_system_prompt = _compose_system_prompt(current_prompt_base, memory_context, history_summary)
    conversation_stopped = False

    # CLI mode: if all pre-defined turns are done (e.g. after checkpoint resume),
    # read the next interactive input so the while loop can enter.
    if runtime.get("cli_mode") and not turn_inputs:
        try:
            while True:
                next_input = input("> ").strip()
                if not next_input:
                    conversation_stopped = True
                    break
                if next_input.startswith("/"):
                    parts = next_input.split(maxsplit=1)
                    cmd = parts[0].lower()
                    if cmd == "/exit":
                        conversation_stopped = True
                        break
                    elif cmd == "/prompt" and len(parts) > 1:
                        prompt_name = parts[1].strip()
                        prompt_path = f"../prompts/{prompt_name}.txt"
                        try:
                            current_prompt_base = _reload_system_prompt(prompt_path, input_file)
                            current_system_prompt = _compose_system_prompt(current_prompt_base, memory_context, history_summary)
                            if conversation_messages and conversation_messages[0]["role"] == "system":
                                conversation_messages[0]["content"] = current_system_prompt
                            print(f"已切换为 {prompt_name}.txt")
                        except Exception as exc:
                            print(f"切换失败: {exc}")
                    else:
                        print(f"未知命令: {next_input} (支持: /exit, /prompt <name>)")
                    continue
                turn_inputs.append({"user_input": next_input, "source": "cli"})
                break
        except (EOFError, KeyboardInterrupt):
            print("\n对话结束。")
            conversation_stopped = True

    while turn_inputs and not conversation_stopped:
        turn_info = turn_inputs[0]  # peek (don't pop yet — pop after success)

        # Check prompt switch
        prompt_switches = runtime.get("prompt_switches", [])
        if prompt_switches:
            new_prompt = _check_prompt_switch(turn_index, prompt_switches, input_file)
            if new_prompt:
                current_prompt_base = new_prompt
                current_system_prompt = _compose_system_prompt(current_prompt_base, memory_context, history_summary)
                if conversation_messages and conversation_messages[0]["role"] == "system":
                    conversation_messages[0]["content"] = current_system_prompt
                print(f"prompt switched at turn {turn_index}")
                trace_prompt_events.append({
                    "event": "prompt_switch",
                    "at_turn": turn_index,
                })

        def _prepare_before_llm(current_messages: list[dict], current_llm_calls: int, _tool_rounds: int) -> dict:
            nonlocal conversation_messages, history_summary
            if current_messages and current_messages[0]["role"] == "system":
                current_messages[0]["content"] = _compose_system_prompt(current_prompt_base, memory_context, history_summary)
            if execution_mode != "integrated" or model_file is None:
                return {"messages": current_messages, "llm_calls_added": 0}
            from b1_compression import _compress_history, _get_max_input_tokens

            max_tokens = _get_max_input_tokens(model_file)
            compression_result = _compress_history(
                current_messages,
                max_tokens,
                str(model_file),
                str(output_dir),
                current_llm_calls + 1,
                mode,
            )
            compressed_messages = compression_result["messages"]
            if compression_result.get("compressed"):
                summary_block = compression_result.get("summary_block", "")
                history_summary = _compose_system_prompt(history_summary, "", summary_block) if history_summary else summary_block
                if compressed_messages and compressed_messages[0]["role"] == "system":
                    compressed_messages[0]["content"] = _compose_system_prompt(current_prompt_base, memory_context, history_summary)
                trace_compress_events.append({
                    "event": "compress",
                    "before_messages": compression_result.get("before_messages"),
                    "after_messages": compression_result.get("after_messages"),
                    "estimated_tokens": compression_result.get("estimated_tokens"),
                    "compressed_messages": compression_result.get("compressed_messages"),
                    "at_turn": turn_index,
                    "at_llm_call": current_llm_calls,
                    "summary_llm_call": compression_result.get("summary_llm_call"),
                })
                return {"messages": compressed_messages, "llm_calls_added": 1}
            return {"messages": compressed_messages, "llm_calls_added": 0}

        def _checkpoint_current_turn(current_messages: list[dict], turn_tool_rounds: int, current_llm_calls: int, stage: str) -> None:
            if execution_mode != "integrated":
                return
            _save_checkpoint(
                current_messages, tool_rounds_total + turn_tool_rounds, current_llm_calls,
                runtime, turn_index, tools_schema, selected_memory,
                execution_mode, output_dir, stage,
                {
                    "current_prompt_base": current_prompt_base,
                    "memory_context": memory_context,
                    "history_summary": history_summary,
                },
            )

        turn_outdir = output_dir / f"turn_{turn_index}"
        turn_outdir.mkdir(parents=True, exist_ok=True)

        # Ensure SystemMessage reflects current prompt
        if conversation_messages and conversation_messages[0]["role"] == "system":
            conversation_messages[0]["content"] = _compose_system_prompt(current_prompt_base, memory_context, history_summary)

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
            append_user=not resume_without_user_append,
            before_llm_callback=_prepare_before_llm,
            checkpoint_callback=_checkpoint_current_turn,
        )
        resume_without_user_append = False
        conversation_messages = turn_result["messages"]
        llm_calls_total = turn_result["llm_calls"]
        tool_rounds_total += turn_result["tool_rounds"]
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

        if turn_result["status"] != "success":
            if not runtime["cli_mode"]:
                break  # batch mode stops on error
            # CLI mode: don't consume the turn, let user retry or skip
            print(f"本轮对话出错 ({turn_result['status']})，请重试或输入 /exit 退出。")
            continue

        turn_inputs.pop(0)  # consume after success
        turn_index += 1

        # --- CLI interactive: read next input if no more pre-defined turns ---
        if runtime["cli_mode"] and not turn_inputs:
            try:
                while True:
                    next_input = input("> ").strip()
                    if not next_input:
                        # empty line = end conversation
                        conversation_stopped = True
                        break
                    if next_input.startswith("/"):
                        # handle commands
                        parts = next_input.split(maxsplit=1)
                        cmd = parts[0].lower()
                        if cmd == "/exit":
                            conversation_stopped = True
                            break
                        elif cmd == "/prompt" and len(parts) > 1:
                            prompt_name = parts[1].strip()
                            prompt_path = f"../prompts/{prompt_name}.txt"
                            try:
                                current_prompt_base = _reload_system_prompt(prompt_path, input_file)
                                current_system_prompt = _compose_system_prompt(current_prompt_base, memory_context, history_summary)
                                if conversation_messages and conversation_messages[0]["role"] == "system":
                                    conversation_messages[0]["content"] = current_system_prompt
                                print(f"已切换为 {prompt_name}.txt")
                            except Exception as exc:
                                print(f"切换失败: {exc}")
                            # stay in the loop, don't add to turn_inputs
                        else:
                            print(f"未知命令: {next_input} (支持: /exit, /prompt <name>)")
                        continue  # read next input
                    # Normal text -> add as a turn
                    turn_inputs.append({"user_input": next_input, "source": "cli"})
                    break
            except (EOFError, KeyboardInterrupt):
                print("\n对话结束。")
                break

    # All turns complete - remove checkpoint
    if execution_mode == "integrated":
        _remove_checkpoint(output_dir)

    # --- final output ---
    final_answer = all_final_answers[-1] if all_final_answers else ""
    write_json(conversation_messages, output_dir / "messages.json")
    write_text(final_answer.strip() + "\n", output_dir / "final_answer.md")
    if execution_mode == "integrated":
        write_json(all_tool_messages, output_dir / "tool_messages.json")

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
        "memory_retrieval": {
            "mode": runtime.get("memory_retrieval_mode", "fixture" if execution_mode == "fixture" else "manual"),
            "top_k": runtime.get("memory_top_k"),
            "use_global_memory": runtime.get("use_global_memory"),
            "selected_ids": [item.get("memory_id") for item in selected_memory.get("selected_memory_docs", [])],
            "status": selected_memory.get("status"),
        },
        "warnings": warnings,
        "error": final_error,
        "compress_events": trace_compress_events,
        "prompt_switch_events": trace_prompt_events,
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
            if trace["status"] == "success":
                trace["status"] = "partial"
            write_json(trace, output_dir / "trace.json")

    if execution_mode == "integrated":
        append_jsonl(
            {
                "timestamp": now_iso(),
                "conversation_id": runtime["conversation_id"],
                "execution_mode": execution_mode,
                "status": trace["status"],
                "llm_mode": mode,
                "tool_rounds_used": tool_rounds_total,
                "llm_call_count": llm_calls_total,
                "elapsed_ms": round((perf_counter() - started) * 1000, 3),
            },
            output_dir / "runtime_log.jsonl",
        )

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
    base_system_prompt = read_text(prompt_path).strip()
    fixture_data = None
    tools_file = memory_file = model_file = None
    if execution_mode == "fixture":
        fixture_data = _load_fixture_inputs(input_file, runtime)
        selected_memory = fixture_data["selected_memory"]
        tools_schema = fixture_data["tools_schema"]
        mode = "fixture"
    else:
        if not tools_config or not memory_config or not model_config:
            raise ValueError("integrated mode requires tools_config, memory_config, and model_config")
        from b3_tool_layer import get_tools_schema
        from b5_memory import load_memory

        tools_file = Path(tools_config).resolve()
        memory_file = Path(memory_config).resolve()
        model_file = Path(model_config).resolve()
        retrieval = None
        selected_memory_ids = list(runtime["selected_memory_ids"])
        load_global_memory = runtime["use_global_memory"]
        if runtime.get("memory_retrieval_mode") == "keyword":
            from b5_memory import search_memory_topk
            retrieval = search_memory_topk(
                str(memory_file),
                runtime["user_input"],
                runtime.get("memory_top_k", 5),
                runtime["use_global_memory"],
            )
            retrieved_ids = [item["memory_id"] for item in retrieval["retrieval_results"]]
            selected_memory_ids = list(dict.fromkeys(retrieved_ids + selected_memory_ids))
            load_global_memory = False
        elif runtime.get("memory_retrieval_mode") == "vector":
            from b5_memory import search_memory_vector_topk
            retrieval = search_memory_vector_topk(
                str(memory_file),
                runtime["user_input"],
                runtime.get("memory_top_k", 5),
                runtime["use_global_memory"],
            )
            retrieved_ids = [item["memory_id"] for item in retrieval["retrieval_results"]]
            selected_memory_ids = list(dict.fromkeys(retrieved_ids + selected_memory_ids))
            load_global_memory = False
        selected_memory = load_memory(
            str(memory_file),
            selected_memory_ids,
            load_global_memory,
            runtime["user_input"],
            str(output_dir),
            retrieval,
        )
        tools_schema = get_tools_schema(str(tools_file), runtime["toolset"], str(output_dir))
        mode = llm_mode or _default_llm_mode(model_file)
    memory_context = _memory_context(selected_memory)
    system_prompt = _compose_system_prompt(base_system_prompt, memory_context)
    messages = [
        {"role": "system", "content": system_prompt},
    ]
    tool_rounds = 0
    llm_calls = 0
    turns = []
    all_tool_messages = []
    final_answer = ""
    status = "success"
    terminal_error = None
    warnings = []
    if selected_memory.get("status") in {"partial", "error"}:
        warnings.append("memory selection completed with errors")

    # --- multi-turn or single-turn execution ---
    has_multiple_turns = bool(runtime.get("turns")) or runtime.get("cli_mode") or runtime.get("resume") or execution_mode == "integrated"
    if has_multiple_turns:
        return _run_conversation_loop(
            runtime=runtime,
            system_prompt=base_system_prompt,
            memory_context=memory_context,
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
        messages = turn_result["messages"]
        tool_rounds = turn_result["tool_rounds"]
        llm_calls = turn_result["llm_calls"]
        turns = turn_result["turns"]
        all_tool_messages = turn_result["all_tool_messages"]
        final_answer = turn_result["final_answer"]
        status = turn_result["status"]
        terminal_error = turn_result["terminal_error"]

    # --- output ---
    write_json(messages, turn_outdir / "messages.json")
    write_json(messages, output_dir / "messages.json")
    if execution_mode == "integrated":
        write_json(all_tool_messages, output_dir / "tool_messages.json")
    write_text(final_answer.strip() + "\n", output_dir / "final_answer.md")
    memory_save = {"requested": runtime["save_memory"], "status": "not_requested"}
    if status != "success" and runtime["save_memory"] != "none":
        memory_save = {"requested": runtime["save_memory"], "status": "skipped", "reason": status}
    trace = {
        "conversation_id": runtime["conversation_id"],
        "execution_mode": execution_mode,
        "status": status,
        "toolset": runtime["toolset"],
        "max_turns": runtime["max_turns"],
        "tool_rounds_used": tool_rounds,
        "llm_call_count": llm_calls,
        "turns": turns,
        "final_answer_path": "final_answer.md",
        "memory_save": memory_save,
        "memory_retrieval": {
            "mode": runtime.get("memory_retrieval_mode", "fixture" if execution_mode == "fixture" else "manual"),
            "top_k": runtime.get("memory_top_k"),
            "use_global_memory": runtime.get("use_global_memory"),
            "selected_ids": [item.get("memory_id") for item in selected_memory.get("selected_memory_docs", [])],
            "status": selected_memory.get("status"),
        },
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
                "memory_retrieval_mode": runtime.get("memory_retrieval_mode", "manual"),
            },
            output_dir / "runtime_log.jsonl",
        )
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the local Agent message and tool loop.")
    parser.add_argument("--input")
    parser.add_argument("--tools_config")
    parser.add_argument("--memory_config")
    parser.add_argument("--model_config")
    parser.add_argument("--llm_mode", choices=["mock", "prompt_json"], default=None)
    parser.add_argument("--outdir", required=True)
    parser.add_argument("--cli", action="store_true", help="Enable CLI interactive multi-turn mode")
    parser.add_argument("--resume", action="store_true", help="Resume from checkpoint.json in outdir")
    parser.add_argument("--batch", help="Path to batch_input.json for batch mode")
    parser.add_argument("--max_workers", type=int, default=1, help="Max parallel tasks in batch mode (default 1)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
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

        if not args.input:
            print("fatal: --input is required (or use --batch for batch mode)", file=sys.stderr)
            return 1

        input_path = resolve_cli_path(args.input)
        outdir = resolve_cli_path(args.outdir)
        outdir.mkdir(parents=True, exist_ok=True)

        if args.cli or args.resume:
            runtime_payload = read_json(input_path)
            if args.cli:
                runtime_payload["cli_mode"] = True
            if args.resume:
                runtime_payload["resume"] = True
            # Write temp input next to the original file so relative paths resolve correctly
            temp_input = input_path.parent / "_runtime_input_cli.json"
            write_json(runtime_payload, temp_input)
            effective_input = str(temp_input)
        else:
            effective_input = str(input_path)

        result = run_agent(
            effective_input,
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


if __name__ == "__main__":
    raise SystemExit(main())
