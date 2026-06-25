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