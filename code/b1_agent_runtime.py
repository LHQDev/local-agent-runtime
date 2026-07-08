from __future__ import annotations

import argparse
import json
import re
import sys
from copy import deepcopy
from pathlib import Path
from time import perf_counter

from common.io_utils import append_jsonl, read_json, read_text, read_yaml, write_json, write_text
from common.logging_utils import now_iso
from common.path_utils import resolve_cli_path, resolve_from_file
from common.schemas import validate_ai_message


# 验收讲解主线：
# 1. run_agent 是 B1 入口，负责读取 runtime_input、配置、prompt、tools、memory。
# 2. B1 不直接实现工具、不直接写长期记忆、不直接造 AIMessage；
#    它通过 B3 获取/执行工具，通过 B4 生成 AIMessage，通过 B5 加载/保存记忆。
# 3. _run_single_turn 是单轮 Agent Loop；_run_conversation_loop 在其外层追加多轮、
#    checkpoint/resume、prompt 切换、历史压缩等进阶能力。
# 4. 所有验收证据最终落到 messages.json、trace.json、tool_messages.json、
#    checkpoint.json、final_answer.md。

# B1 主运行时：串起 B5 记忆、B3 工具、B4 AIMessage，并负责产物落盘。
def _validate_runtime_input(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("runtime_input.json must contain an object")

    # 执行模式：integrated 调真实模块，fixture 用固定样例验收。
    execution_mode = payload.setdefault("execution_mode", "integrated")
    if execution_mode not in {"integrated", "fixture"}:
        raise ValueError("execution_mode must be integrated or fixture")

    # runtime_input 的最小必填字段。
    required = ["conversation_id", "user_input", "system_prompt_path", "toolset", "max_turns", "save_memory"]
    missing = [field for field in required if field not in payload]
    if missing:
        raise ValueError(f"runtime input missing: {', '.join(missing)}")

    # 基础类型校验，避免 Agent loop 中途才报错。
    if not isinstance(payload["conversation_id"], str) or not payload["conversation_id"]:
        raise ValueError("conversation_id must be a non-empty string")
    if not isinstance(payload["user_input"], str) or not payload["user_input"].strip():
        raise ValueError("user_input must be a non-empty string")
    if not isinstance(payload["max_turns"], int) or isinstance(payload["max_turns"], bool) or payload["max_turns"] < 1:
        raise ValueError("max_turns must be a positive integer")
    if payload["save_memory"] not in {"none", "conversation", "global"}:
        raise ValueError("save_memory must be none, conversation, or global")

    # fixture 模式需要预置 memory、tools schema、AIMessage、ToolMessage。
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

    # integrated 模式才会真正连接 B5 记忆和 B3 工具配置。
    else:
        selected_ids = payload.setdefault("selected_memory_ids", [])
        if not isinstance(selected_ids, list) or not all(isinstance(item, str) for item in selected_ids):
            raise ValueError("selected_memory_ids must be a list of strings")
        payload.setdefault("use_global_memory", False)
        if not isinstance(payload["use_global_memory"], bool):
            raise ValueError("use_global_memory must be boolean")

        # 记忆检索支持手动、关键词、向量三种方式。
        payload.setdefault("memory_retrieval_mode", "manual")
        if payload["memory_retrieval_mode"] not in {"manual", "keyword", "vector"}:
            raise ValueError("memory_retrieval_mode must be manual, keyword, or vector")
        payload.setdefault("memory_top_k", 5)
        if not isinstance(payload["memory_top_k"], int) or isinstance(payload["memory_top_k"], bool) or payload["memory_top_k"] < 1:
            raise ValueError("memory_top_k must be a positive integer")
        payload.setdefault("enable_plan", False)
        if not isinstance(payload["enable_plan"], bool):
            raise ValueError("enable_plan must be boolean")

    # 多轮对话的后续用户输入。
    turns = payload.setdefault("turns", [])
    if not isinstance(turns, list):
        raise ValueError("turns must be a list")
    for i, turn in enumerate(turns):
        if not isinstance(turn, dict):
            raise ValueError(f"turn {i} must be an object")
        if not isinstance(turn.get("user_input"), str) or not turn["user_input"].strip():
            raise ValueError(f"turn {i} user_input must be a non-empty string")

    # CLI 模式会进入交互式多轮输入。
    cli_mode = payload.setdefault("cli_mode", False)
    if not isinstance(cli_mode, bool):
        raise ValueError("cli_mode must be boolean")

    # resume=true 时尝试从 checkpoint.json 恢复。
    payload.setdefault("resume", False)
    if not isinstance(payload["resume"], bool):
        raise ValueError("resume must be boolean")

    # Prompt 切换：可以切到模板文件，也可以直接切到临时 prompt 文本。
    prompt_switches = payload.setdefault("prompt_switches", [])
    if not isinstance(prompt_switches, list):
        raise ValueError("prompt_switches must be a list")
    for i, sw in enumerate(prompt_switches):
        if not isinstance(sw, dict):
            raise ValueError(f"prompt_switch {i} must be an object")
        if not isinstance(sw.get("after_user_turn"), int) or isinstance(sw["after_user_turn"], bool) or sw["after_user_turn"] < 0:
            raise ValueError(f"prompt_switch {i} after_user_turn must be a non-negative integer")
        has_prompt_path = isinstance(sw.get("prompt_path"), str) and bool(sw["prompt_path"].strip())
        has_prompt_text = isinstance(sw.get("prompt_text"), str) and bool(sw["prompt_text"].strip())
        if has_prompt_path == has_prompt_text:
            raise ValueError(f"prompt_switch {i} must contain exactly one of prompt_path or prompt_text")

    return payload

def _extract_memory_answer(content: str, max_chars: int = 500) -> str:
    match = re.search(r"## Final Answer\s*\n\s*(.*?)(?=\n## |\Z)", content, re.S)
    text = match.group(1).strip() if match else content.strip()
    text = re.sub(r"```.*?```", "", text, flags=re.S).strip()
    return text[:max_chars].strip()


def _extract_memory_user_facts(content: str, max_items: int = 4, max_chars: int = 160) -> list[str]:
    match = re.search(r"## Messages\s*\n\s*```json\s*\n(.*?)\n```", content, re.S)
    if not match:
        return []
    try:
        messages = json.loads(match.group(1))
    except Exception:
        return []
    facts = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        item = str(message.get("content", "")).strip()
        if not item:
            continue
        facts.append(item[:max_chars])
        if len(facts) >= max_items:
            break
    return facts


# 把 B5 选中的记忆拼进 SystemMessage，便于模型在回答时引用。
def _memory_context(selected_memory: dict) -> str:
    sections = []
    for document in selected_memory.get("selected_memory_docs", []):
        content = str(document.get("content", ""))
        answer = _extract_memory_answer(content)
        user_facts = _extract_memory_user_facts(content)
        lines = [
            f'<memory id="{document["memory_id"]}" type="{document["memory_type"]}">',
            f'title: {document.get("title", document["memory_id"])}',
        ]
        if answer:
            lines.append(f'final_answer: {answer}')
        for fact in user_facts:
            lines.append(f'user_fact: {fact}')
        lines.append("</memory>")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)

#从 model.yaml 读默认推理模式
def _default_llm_mode(model_config: Path) -> str:
    # 默认 LLM 模式来自 model_config；演示时常用 mock 保证稳定。
    config = read_yaml(model_config)
    return config.get("runtime", {}).get("default_mode", "mock")


def _checkpoint_path(output_dir: Path) -> Path:
    # 断点续跑只认当前输出目录下的 checkpoint.json。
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
    step_state: dict | None = None,
) -> Path:
    """Save current Agent state to checkpoint.json."""
    # 既支持轮级恢复，也支持本轮工具调用完成后的步级恢复。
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
    if step_state:
        checkpoint["step_state"] = step_state
    path = _checkpoint_path(output_dir)
    write_json(checkpoint, path)
    print(f"checkpoint saved: {path}")
    return path


def _load_checkpoint(output_dir: Path) -> dict | None:
    """Load checkpoint if it exists, otherwise return None."""
    # 恢复时会校验关键字段，避免读到坏存档。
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
    # 全部轮次成功结束后删除 checkpoint，表示无需再恢复。
    path = _checkpoint_path(output_dir)
    if path.is_file():
        path.unlink()
        print(f"checkpoint removed: {path}")


def generate_ai_message(*args, **kwargs) -> dict:
    """Lazy B4 proxy retained as the integrated-mode injection point."""
    # B1 不直接造 AIMessage，统一交给 B4。
    # batch 模式会在 b1_batch.py 中给这个代理加锁，避免本地模型多线程并发不安全。
    from b4_local_agent_llm import generate_ai_message as b4_generate_ai_message

    return b4_generate_ai_message(*args, **kwargs)


def _load_fixture_inputs(input_file: Path, runtime: dict) -> dict:
    # fixture 模式读取固定样例，适合无模型、无工具环境下做验收。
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
    # fixture 模式下按 tool_call_id 找回预置 ToolMessage。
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
    checkpoint_writer=None,
    resume_step: dict | None = None,
) -> dict:
    """Run a single turn of the Agent loop starting from a HumanMessage.

    Returns a dict with keys: messages, tool_rounds, llm_calls, turns,
    final_answer, status, terminal_error, all_tool_messages.
    """
    # 单轮核心闭环：User -> B4 AIMessage -> 可选 B3 ToolMessage -> B4 继续。
    # 验收时重点看 trace.turns：每个 turn 记录一次 B4 输出、工具调用结果和耗时。
    # 如果 AIMessage 没有 tool_calls，本轮结束；如果有 tool_calls，B1 调 B3 后再回到 B4。
    step_state = resume_step if isinstance(resume_step, dict) and resume_step.get("turn_index") == turn_index else None
    if not step_state:
        messages.append({"role": "user", "content": user_input})
    turns = deepcopy(step_state.get("turns_so_far", [])) if step_state else []
    all_tool_messages = deepcopy(step_state.get("all_tool_messages_so_far", [])) if step_state else []
    resume_phase = step_state.get("phase") if step_state else None
    final_answer = ""
    status = "success"
    terminal_error = None

    while True:
        turn_start = perf_counter()
        if resume_phase == "tool_calls":
            ai_message = deepcopy(step_state["ai_message"])
            llm_status = step_state.get("llm_status", "success")
            llm_error = step_state.get("llm_error")
            turn = deepcopy(step_state["current_turn"])
            completed_tool_messages = deepcopy(step_state.get("completed_tool_messages", []))
            resume_phase = None
        else:
            llm_calls += 1
            # fixture 直接取预置 AIMessage，integrated 则调用 B4。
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
                    planning="plan_and_execute" if runtime.get("enable_plan") else "none",
                    tools_config=str(tools_file) if tools_file else None,
                    toolset=runtime.get("toolset"),
                )
                if not isinstance(llm_result, dict) or not isinstance(llm_result.get("ai_message"), dict):
                    raise ValueError("B4 result must contain an ai_message object")
                ai_message = llm_result["ai_message"]
                llm_status = llm_result.get("status")
                llm_error = llm_result.get("error")
            messages.append(ai_message)
            # turn 会写入 trace，方便验收时看每次 LLM/工具调用。
            turn = {
                "turn_index": llm_calls,
                "ai_message": ai_message,
                "llm_status": llm_status,
                "llm_error": llm_error,
                "tool_messages": [],
                "latency_ms": None,
            }
            completed_tool_messages = []
        if llm_status != "success":
            # B4 没能产出合法 AIMessage 时，终止本轮并记录错误。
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
            # 没有 tool_calls 就说明模型给出了最终回答。
            final_answer = ai_message["content"]
            print(f"content: {final_answer}")
            turn["latency_ms"] = round((perf_counter() - turn_start) * 1000, 3)
            turns.append(turn)
            break
        if tool_rounds >= runtime["max_turns"]:
            # max_turns 防止模型无限请求工具。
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
            messages.extend(tool_messages)
            all_tool_messages.extend(tool_messages)
        else:
            # 有 tool_calls 时逐个交给 B3，完成一个就写一次 checkpoint。
            from b3_tool_layer import execute_tool_calls as _b3_execute

            tool_messages = list(completed_tool_messages)
            if checkpoint_writer:
                checkpoint_writer(
                    messages,
                    tool_rounds,
                    llm_calls,
                    {
                        "phase": "tool_calls",
                        "turn_index": turn_index,
                        "user_input": user_input,
                        "ai_message": ai_message,
                        "llm_status": llm_status,
                        "llm_error": llm_error,
                        "tool_calls": tool_calls,
                        "completed_tool_messages": tool_messages,
                        "current_turn": turn,
                        "turns_so_far": turns,
                        "all_tool_messages_so_far": all_tool_messages,
                    },
                )
            for tool_index, raw_call in enumerate(tool_calls):
                if tool_index < len(completed_tool_messages):
                    continue
                single_call = deepcopy(raw_call)
                single_call.setdefault("id", f"call_{tool_index + 1:03d}")
                step_messages = _b3_execute(
                    [single_call],
                    str(tools_file),
                    runtime["toolset"],
                    str(output_dir),
                )
                messages.extend(step_messages)
                all_tool_messages.extend(step_messages)
                tool_messages.extend(step_messages)
                turn["tool_messages"] = tool_messages
                write_json(tool_messages, output_dir / "tool_messages.json")
                if checkpoint_writer:
                    checkpoint_writer(
                        messages,
                        tool_rounds,
                        llm_calls,
                        {
                            "phase": "tool_calls",
                            "turn_index": turn_index,
                            "user_input": user_input,
                            "ai_message": ai_message,
                            "llm_status": llm_status,
                            "llm_error": llm_error,
                            "tool_calls": tool_calls,
                            "completed_tool_messages": tool_messages,
                            "current_turn": turn,
                            "turns_so_far": turns,
                            "all_tool_messages_so_far": all_tool_messages,
                        },
                    )
        tool_rounds += 1
        turn["tool_messages"] = tool_messages
        turn["latency_ms"] = round((perf_counter() - turn_start) * 1000, 3)
        turns.append(turn)
        if checkpoint_writer:
            checkpoint_writer(
                messages,
                tool_rounds,
                llm_calls,
                {
                    "phase": "before_next_llm",
                    "turn_index": turn_index,
                    "user_input": user_input,
                    "turns_so_far": turns,
                    "all_tool_messages_so_far": all_tool_messages,
                },
            )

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
    # /prompt 和 prompt_switches 读取的都是这里。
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
        switches: List of {"after_user_turn": int, "prompt_path": str} or
            {"after_user_turn": int, "prompt_text": str}.
        input_file: Path to the runtime_input.json for relative path resolution.

    Returns:
        New system prompt string if a switch occurred, None otherwise.
    """
    # after_user_turn=N 表示第 N 轮用户输入之后，下一轮开始前切换。
    for switch in switches:
        if switch.get("after_user_turn") == current_turn - 1:
            if isinstance(switch.get("prompt_text"), str):
                return switch["prompt_text"].strip()
            return _reload_system_prompt(switch["prompt_path"], input_file)
    return None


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
    # 验收讲解：这里是多轮总调度，不是每轮重新开始。
    # conversation_messages 会被持续传下去，B1 在同一上下文中追加用户轮次。
    # 多轮入口：预置 turns、CLI 交互、Web 注入的多轮请求都走这里。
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
    # 历史压缩的滚动摘要：每次压缩都把“旧摘要 + 本次旧消息”合并成新摘要。
    # 最终只保留一段摘要，但它应该覆盖更早历史的关键信息。
    rolling_history_summary = ""

    if selected_memory.get("status") in {"partial", "error"}:
        warnings.append("memory selection completed with errors")

    # 断点恢复：resume 或 CLI 启动时优先检查 checkpoint。
    checkpoint = None
    if runtime.get("resume") or runtime.get("cli_mode"):
        checkpoint = _load_checkpoint(output_dir)
        if checkpoint and not runtime.get("resume") and runtime.get("cli_mode"):
            # CLI 模式会询问是否恢复，Web/API 模式由 resume 字段决定。
            answer = input("检测到上次存档，是否从中恢复？(y/n): ").strip().lower()
            if answer not in ("y", "yes"):
                checkpoint = None
                print("从头开始运行。")
            else:
                print("从存档恢复...")

    if checkpoint:
        # 从存档恢复 messages、轮次计数、工具 schema 和记忆选择。
        conversation_messages = checkpoint["messages"]
        tool_rounds_total = checkpoint["tool_rounds"]
        llm_calls_total = checkpoint["llm_calls"]
        turn_index = checkpoint["turn_index"]
        tools_schema = checkpoint["tools_schema"]
        selected_memory = checkpoint["selected_memory"]
        execution_mode = checkpoint["execution_mode"]
        # 只保留还没完成的用户轮次，避免重复执行。
        all_turn_inputs = [{"user_input": runtime["user_input"], "source": "initial"}]
        for t in runtime.get("turns", []):
            all_turn_inputs.append({"user_input": t["user_input"], "source": "batch"})
        turn_inputs = all_turn_inputs[turn_index - 1:]  # skip completed turns
        # SystemMessage 也从 checkpoint 恢复，保留已切换的 prompt。
        if conversation_messages and conversation_messages[0]["role"] == "system":
            current_system_prompt = conversation_messages[0]["content"]
        resume_step = checkpoint.get("step_state")

    # 非恢复模式：把初始 user_input 和 turns 拼成待执行队列。
    if not checkpoint:
        turn_inputs: list[dict] = [{"user_input": runtime["user_input"], "source": "initial"}]
        for t in runtime.get("turns", []):
            turn_inputs.append({"user_input": t["user_input"], "source": "batch"})

        turn_index = 1
        current_system_prompt = system_prompt
        resume_step = None
    conversation_stopped = False

    # CLI 预置轮次结束后，继续读取用户交互输入。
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
                    elif cmd == "/prompt-text" and len(parts) > 1:
                        current_system_prompt = parts[1].strip()
                        print("已切换为临时 prompt 文本")
                    elif cmd == "/prompt" and len(parts) > 1:
                        prompt_name = parts[1].strip()
                        prompt_path = f"../prompts/{prompt_name}.txt"
                        try:
                            current_system_prompt = _reload_system_prompt(prompt_path, input_file)
                            print(f"已切换为 {prompt_name}.txt")
                        except Exception as exc:
                            print(f"切换失败: {exc}")
                    else:
                        print(f"未知命令: {next_input} (支持: /exit, /prompt <name>, /prompt-text <text>)")
                    continue
                turn_inputs.append({"user_input": next_input, "source": "cli"})
                break
        except (EOFError, KeyboardInterrupt):
            print("\n对话结束。")
            conversation_stopped = True

    while turn_inputs and not conversation_stopped:
        turn_info = turn_inputs[0]  # peek (don't pop yet — pop after success)
        current_resume_step = resume_step if isinstance(resume_step, dict) and resume_step.get("turn_index") == turn_index else None

        # 每轮开始前检查是否需要切换 System Prompt。
        prompt_switches = runtime.get("prompt_switches", [])
        if prompt_switches and not current_resume_step:
            new_prompt = _check_prompt_switch(turn_index, prompt_switches, input_file)
            if new_prompt:
                current_system_prompt = new_prompt
                print(f"prompt switched at turn {turn_index}")
                trace_prompt_events.append({
                    "event": "prompt_switch",
                    "at_turn": turn_index,
                })
        # 本轮开始时先把当前 prompt 写回 SystemMessage。
        # 注意：必须放在历史压缩之前，否则压缩追加到 SystemMessage 的摘要会被覆盖。
        if not current_resume_step and conversation_messages and conversation_messages[0]["role"] == "system":
            conversation_messages[0]["content"] = current_system_prompt


        # 每轮开始前检查历史是否超长，超长则调用 B1 压缩。
        if execution_mode == "integrated" and model_file is not None and not current_resume_step:
            from b1_compression import _compress_history, _get_max_input_tokens

            max_tokens = _get_max_input_tokens(model_file)
            before_len = len(conversation_messages)
            # _compress_history 只压缩后续传给 B4 的 messages 上下文。
            # trace.turns 作为审计日志仍然完整保留，不会因为压缩被删除。
            conversation_messages, rolling_history_summary = _compress_history(
                conversation_messages,
                max_tokens,
                str(model_file),
                str(output_dir),
                llm_calls_total + 1,
                previous_summary=rolling_history_summary,
            )
            if len(conversation_messages) < before_len:
                # compress_events 是验收历史压缩的主证据：
                # before_messages/after_messages 展示压缩前后上下文条数变化。
                trace_compress_events.append({
                    "event": "compress",
                    "before_messages": before_len,
                    "after_messages": len(conversation_messages),
                    "at_turn": turn_index,
                    "at_llm_call": llm_calls_total,
                })
            elif rolling_history_summary.strip() and conversation_messages and conversation_messages[0]["role"] == "system":
                # 没有新压缩时也继续把滚动摘要放进 SystemMessage，避免旧上下文丢失。
                conversation_messages[0]["content"] = (
                    current_system_prompt
                    + "\n\n## 历史对话摘要\n\n"
                    + "以下为之前对话轮次的压缩摘要，保留关键信息：\n"
                    + rolling_history_summary.strip()
                )

        # 真正跑本轮前先保存 checkpoint，方便失败后续跑。
        if execution_mode == "integrated" and not current_resume_step:
            _save_checkpoint(
                conversation_messages, tool_rounds_total, llm_calls_total,
                runtime, turn_index, tools_schema, selected_memory,
                execution_mode, output_dir,
            )

        turn_outdir = output_dir / f"turn_{turn_index}"
        turn_outdir.mkdir(parents=True, exist_ok=True)



        llm_calls_before = llm_calls_total
        tool_rounds_before = tool_rounds_total

        def write_step_checkpoint(
            current_messages: list[dict],
            current_tool_rounds: int,
            current_llm_calls: int,
            step_state: dict | None = None,
        ) -> None:
            _save_checkpoint(
                current_messages,
                tool_rounds_before + current_tool_rounds,
                current_llm_calls,
                runtime,
                turn_index,
                tools_schema,
                selected_memory,
                execution_mode,
                output_dir,
                step_state,
            )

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
            checkpoint_writer=write_step_checkpoint if execution_mode == "integrated" else None,
            resume_step=current_resume_step,
        )
        resume_step = None
        conversation_messages = turn_result["messages"]
        llm_calls_total = turn_result["llm_calls"]
        tool_rounds_total += turn_result["tool_rounds"]
        all_turns.extend(turn_result["turns"])
        all_tool_messages.extend(turn_result["all_tool_messages"])
        all_final_answers.append(turn_result["final_answer"])

        if turn_result["status"] != "success":
            final_status = turn_result["status"]
            final_error = turn_result["terminal_error"]

        # 每轮单独落盘，验收时可以打开 turn_N 看过程。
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
            # CLI 模式失败不消耗本轮，允许用户重试。
            print(f"本轮对话出错 ({turn_result['status']})，请重试或输入 /exit 退出。")
            continue

        turn_inputs.pop(0)  # consume after success
        turn_index += 1

        # CLI 模式下没有预置输入后，继续读下一句或命令。
        if runtime["cli_mode"] and not turn_inputs:
            try:
                while True:
                    next_input = input("> ").strip()
                    if not next_input:
                        # empty line = end conversation
                        conversation_stopped = True
                        break
                    if next_input.startswith("/"):
                        # /prompt 切模板，/prompt-text 切临时文本。
                        parts = next_input.split(maxsplit=1)
                        cmd = parts[0].lower()
                        if cmd == "/exit":
                            conversation_stopped = True
                            break
                        elif cmd == "/prompt-text" and len(parts) > 1:
                            current_system_prompt = parts[1].strip()
                            print("已切换为临时 prompt 文本")
                            # stay in the loop, don't add to turn_inputs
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
                            print(f"未知命令: {next_input} (支持: /exit, /prompt <name>, /prompt-text <text>)")
                        continue  # read next input
                    # Normal text -> add as a turn
                    turn_inputs.append({"user_input": next_input, "source": "cli"})
                    break
            except (EOFError, KeyboardInterrupt):
                print("\n对话结束。")
                break

    # 所有轮次完成后删除 checkpoint，表示任务已正常闭环。
    if execution_mode == "integrated":
        _remove_checkpoint(output_dir)

    # 根目录汇总最终 messages、final_answer 和 trace。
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
        "warnings": warnings,
        "error": final_error,
        "compress_events": trace_compress_events,
        "prompt_switch_events": trace_prompt_events,
    }
    write_json(trace, output_dir / "trace.json")

    # 成功后按 save_memory 策略写回 B5 记忆。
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
        # runtime_log.jsonl 是轻量运行日志，方便按 conversation_id 回看。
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
    # 对外主入口：Web server、CLI、batch 最终都会调用到这里或它的包装。
    # 验收讲解：这里决定执行模式、加载 B3/B4/B5 配置，并选择单轮或多轮流程。
    started = perf_counter()
    input_file = Path(input_path).resolve()
    output_dir = Path(outdir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    runtime = _validate_runtime_input(read_json(input_file))
    print(f"user_input: {runtime['user_input']}")
    execution_mode = runtime["execution_mode"]
    # 先读取基础 System Prompt，后面可能拼记忆或被 prompt switch 替换。
    prompt_path = resolve_from_file(runtime["system_prompt_path"], input_file)
    system_prompt = read_text(prompt_path).strip()
    fixture_data = None
    tools_file = memory_file = model_file = None
    if execution_mode == "fixture":
        # fixture 不碰外部模块，只用固定 JSON 产物复现流程。
        fixture_data = _load_fixture_inputs(input_file, runtime)
        selected_memory = fixture_data["selected_memory"]
        tools_schema = fixture_data["tools_schema"]
        mode = "fixture"
    else:
        # integrated 模式加载 B3 工具、B5 记忆、模型配置。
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
            # 关键词检索：先搜出相关记忆 id，再交给 load_memory。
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
            # 向量检索：同样只改变选中的记忆集合。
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
    if memory_context:
        # B5 记忆最终通过 SystemMessage 进入模型上下文。
        system_prompt = f"{system_prompt}\n\n{memory_context}"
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

    # 有 turns、CLI 或 prompt_switch 时走多轮 loop，否则走单轮。
    has_multiple_turns = bool(runtime.get("turns")) or runtime.get("cli_mode") or bool(runtime.get("prompt_switches"))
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
        # 单轮也写 turn_1，和多轮输出目录结构保持一致。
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

    # 单轮根目录汇总输出，Web 和验收脚本主要读这些文件。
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
        # 单轮成功后也支持写回 B5 记忆。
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
        # 追加一条运行摘要，便于批量查看历史。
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
    # CLI 支持单任务、交互模式和批量任务三种入口。
    parser = argparse.ArgumentParser(description="Run the local Agent message and tool loop.")
    parser.add_argument("--input")
    parser.add_argument("--tools_config")
    parser.add_argument("--memory_config")
    parser.add_argument("--model_config")
    parser.add_argument("--llm_mode", choices=["mock", "prompt_json"], default=None)
    parser.add_argument("--outdir", required=True)
    parser.add_argument("--cli", action="store_true", help="Enable CLI interactive multi-turn mode")
    parser.add_argument("--batch", help="Path to batch_input.json for batch mode")
    parser.add_argument("--max_workers", type=int, default=1, help="Max parallel tasks in batch mode (default 1)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.batch:
            # 批量任务由 b1_batch 负责调度多个 run_agent。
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

        if args.cli:
            # CLI 模式临时写一份输入文件，保证相对路径仍按原文件解析。
            runtime_payload = read_json(input_path)
            runtime_payload["cli_mode"] = True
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
