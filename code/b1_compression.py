from __future__ import annotations

import re
from pathlib import Path

from common.io_utils import read_yaml


def _fallback_summary(messages_to_compress: list[dict]) -> str:
    lines = []
    for message in messages_to_compress:
        role = message.get("role", "unknown")
        content = message.get("content", "")
        if not content and message.get("tool_calls"):
            names = ", ".join(call.get("name", "unknown") for call in message.get("tool_calls", []))
            content = f"请求调用工具：{names}"
        if not isinstance(content, str):
            content = str(content)
        content = " ".join(content.split())
        if content:
            lines.append(f"- {role}: {content[:160]}")
    return "\n".join(lines[:8]) or "旧对话主要包含已压缩的历史消息。"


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
    mode: str,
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
        mode,
        output_dir,
        f"compress_summary_{call_index:03d}",
    )
    if result.get("status") == "success":
        content = result["ai_message"].get("content", "").strip()
        if content:
            return content
    return _fallback_summary(messages_to_compress)


def _compress_history(
    messages: list[dict],
    max_tokens: int,
    model_file: str,
    output_dir: str,
    compress_call_index: int,
    mode: str = "mock",
    _keep_recent: int = 6,
) -> dict:
    """Compress old messages into a summary appended to SystemMessage.

    Args:
        messages: Full message list.
        max_tokens: Token limit threshold.
        model_file: Path to model config.
        output_dir: Output directory for artifacts.
        compress_call_index: Running counter for naming summary artifacts.
        _keep_recent: Number of most recent messages to preserve (default 6).

    Returns:
        Dict containing messages plus compression metadata.
    """
    estimated = _estimate_tokens(messages)
    if estimated <= max_tokens:
        return {
            "messages": messages,
            "compressed": False,
            "estimated_tokens": estimated,
        }

    # Preserve SystemMessage + last N messages
    system_message = messages[0] if messages and messages[0]["role"] == "system" else None
    preserved = messages[-_keep_recent:] if len(messages) > _keep_recent else messages[1:]
    to_compress = messages[1:-_keep_recent] if len(messages) > _keep_recent else []

    if not to_compress:
        return {
            "messages": messages,
            "compressed": False,
            "estimated_tokens": estimated,
        }

    summary = _generate_summary(to_compress, model_file, output_dir, compress_call_index, mode)

    summary_block = (
        "## 历史对话摘要\n\n"
        "以下为之前对话轮次的压缩摘要，保留关键信息：\n"
        f"{summary}"
    )
    if system_message:
        compressed = [dict(system_message)] + preserved
    else:
        compressed = [{"role": "system", "content": summary_block}] + preserved

    return {
        "messages": compressed,
        "compressed": True,
        "summary_block": summary_block,
        "estimated_tokens": estimated,
        "before_messages": len(messages),
        "after_messages": len(compressed),
        "compressed_messages": len(to_compress),
        "summary_llm_call": compress_call_index,
    }
