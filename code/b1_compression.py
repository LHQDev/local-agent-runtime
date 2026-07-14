from __future__ import annotations

import re
from pathlib import Path

from common.io_utils import read_yaml


# B1 历史压缩说明：
# - 这个文件只处理“运行时 messages 上下文太长”的问题，不是 B5 的长期记忆压缩。
# - 策略是保留最近若干条原始消息，把更早的消息合并进 rolling summary。
# - 最终传给 B4 的上下文形态是：SystemPrompt + 历史摘要 + 最近消息。
# - trace.compress_events 记录是否触发压缩；compress_summary_xxx 文件记录摘要生成产物。
SUMMARY_HEADER = "\n\n## 历史对话摘要\n\n以下为之前对话轮次的压缩摘要，保留关键信息：\n"


def _estimate_tokens(messages: list[dict]) -> int:
    """Estimate token count from character count.

    Rough heuristic: Chinese ~1.5 chars/token, English ~4 chars/token.
    """
    # 这里不依赖 tokenizer，只用字符数粗估，目的是稳定触发/跳过压缩。
    # 验收时可以说明：阈值来自 model.yaml 的 context.max_input_tokens。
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
    # 摘要也走 B4，这样压缩结果是模型生成的自然语言摘要。
    # 如果 B4 输出失败，外层会走 _fallback_summary，避免空摘要。
    summary_prompt = [
        {
            "role": "system",
            "content": (
                "你是一个对话摘要助手。请将以下对话历史压缩为简洁的摘要，"
                "保留关键信息：用户意图、已完成的工具调用及其结果、每轮对话的核心结论。"
                "如果输入中包含已有历史摘要，请把它和新增对话合并成一段新的滚动摘要。"
                "用中文输出，不超过500字。"
            ),
        },
        {
            "role": "user",
            "content": (
                "请为以下对话生成摘要：\n\n"
                + "\n".join(
                    f"[{m.get('role', 'unknown')}]: {str(m.get('content', ''))[:500]}"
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
        "prompt_json",
        output_dir,
        f"compress_summary_{call_index:03d}",
    )
    if result.get("status") == "success":
        content = result["ai_message"].get("content", "")
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def _clean_summary_prefix(summary: str) -> str:
    """Remove repeated rolling-summary labels before merging summaries."""
    cleaned = summary.strip()
    while cleaned.startswith("已有摘要："):
        cleaned = cleaned[len("已有摘要："):].strip()
    return cleaned


def _fallback_summary(messages_to_compress: list[dict], previous_summary: str = "") -> str:
    # 兜底摘要：真实模型没有返回 content 时，用规则拼出短摘要。
    # 这样历史压缩不会退化成“只裁剪、不保留信息”。
    parts = []
    clean_previous = _clean_summary_prefix(previous_summary)
    if clean_previous:
        parts.append("已有摘要：" + clean_previous)
    for message in messages_to_compress:
        content = message.get("content", "")
        if isinstance(content, str) and content.strip():
            role = message.get("role", "unknown")
            parts.append(f"{role}: {content.strip()[:180]}")
        tool_calls = message.get("tool_calls", [])
        if tool_calls:
            names = ", ".join(str(call.get("name", "unknown")) for call in tool_calls if isinstance(call, dict))
            if names:
                parts.append(f"assistant requested tools: {names}")
    return "；".join(parts)[:800] or "摘要生成失败。"


def _compress_history(
    messages: list[dict],
    max_tokens: int,
    model_file: str,
    output_dir: str,
    compress_call_index: int,
    previous_summary: str = "",
    _keep_recent: int = 6,
) -> tuple[list[dict], str]:
    """Compress old messages into a rolling summary appended to SystemMessage.

    Returns:
        A pair of (compressed_messages, rolling_summary). The rolling summary
        merges the previous summary with the newly compressed message window.
    """
    # previous_summary 是上一轮压缩留下的摘要。
    # 本轮压缩时把 previous_summary 和新被压缩的旧消息一起总结，
    # 所以最终只有一段摘要，但它是滚动合并后的摘要。
    estimated_messages = list(messages)
    if previous_summary.strip():
        estimated_messages = estimated_messages + [{"role": "system", "content": previous_summary.strip()}]
    estimated = _estimate_tokens(estimated_messages)
    if estimated <= max_tokens:
        return messages, previous_summary

    system_message = messages[0] if messages and messages[0].get("role") == "system" else None
    # 压缩后完整保留最近 _keep_recent 条消息，保证模型还能看到最新上下文细节。
    preserved = messages[-_keep_recent:] if len(messages) > _keep_recent else messages[1:]
    # system 和最近消息不压缩；中间较早的 user/assistant/tool 消息进入摘要。
    to_compress = messages[1:-_keep_recent] if len(messages) > _keep_recent else []

    if not to_compress:
        return messages, previous_summary

    summary_source = []
    if previous_summary.strip():
        summary_source.append({
            "role": "system",
            "content": "已有历史摘要：\n" + previous_summary.strip(),
        })
    summary_source.extend(to_compress)

    summary = _generate_summary(summary_source, model_file, output_dir, compress_call_index)
    if not summary:
        summary = _fallback_summary(to_compress, previous_summary)

    summary_block = SUMMARY_HEADER + summary
    if system_message:
        new_system = dict(system_message)
        new_system["content"] = str(system_message.get("content", "")) + summary_block
        compressed = [new_system] + preserved
    else:
        compressed = [{"role": "system", "content": summary_block}] + preserved

    return compressed, summary
