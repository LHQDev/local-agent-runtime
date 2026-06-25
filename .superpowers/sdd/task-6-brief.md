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