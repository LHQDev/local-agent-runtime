# Task 6: System Prompt Template Switching - Report

## Status: Completed

### Changes Made

1. **Created `prompts/brief_agent.txt`** - A concise prompt template for brief responses.

2. **Modified `code/b1_agent_runtime.py`**:
   - Added `prompt_switches` validation in `_validate_runtime_input()` - validates field is a list of objects with `after_user_turn` (non-negative int) and `prompt_path` (non-empty string).
   - Replaced the stub `_reload_system_prompt()` docstring with proper documentation.
   - Added `_check_prompt_switch()` function - checks if a switch is scheduled for the current turn by matching `after_user_turn` against `current_turn - 1`.
   - Integrated prompt switch check at the start of each turn in `_run_conversation_loop()` - checks `runtime["prompt_switches"]` before compression and single-turn execution.
   - Added `trace_prompt_events` initialization and included `"prompt_switch_events"` in the trace dict output.
   - Updated the CLI `/prompt` handler to actually call `_reload_system_prompt()` and display success/failure messages.

3. **Created `data/b1_adv_prompt_switch.json`** - Test input with `prompt_switches` config requesting switch to `brief_agent.txt` after turn 1.

### Test Results

- Ran `python b1_agent_runtime.py --input ../data/b1_adv_prompt_switch.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_prompt_switch_test`
- Output: status=success, 2 turns completed
- `prompt switched at turn 2` was printed during execution
- `trace.json` contains `"prompt_switch_events": [{"event": "prompt_switch", "at_turn": 2}]`

### Commit

Commit `0ebe72d` with message: `[B1] feat(adv5): system prompt switching via plan (prompt_switches) and CLI (/prompt command)`

Files in commit:
- `code/b1_agent_runtime.py`
- `prompts/brief_agent.txt`
- `data/b1_adv_prompt_switch.json`

### Concerns

- The mock LLM always returns the same canned answer regardless of system prompt, so the brief_agent.txt effect cannot be observed in mock mode. In production with a real LLM, the switch would cause turn 2 to produce a one-sentence answer.
- The `memory/memory_index.json` auto-generated entry from previous test runs was not committed.
