# Task 1: Extract _run_single_turn() from run_agent()

## Status: DONE

## Commit

8a7ff0b - [B1] refactor: extract _run_single_turn() from run_agent()

## Test Summary

**Command:**
```
cd D:/git/lhq_agent/code
python b1_agent_runtime.py --input ../data/runtime_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_refactor_test
```

**Result:** Exit code 0, status `success`

**Output files verified:**
- `messages.json`: 5 messages in sequence `system -> user -> assistant(tool_calls) -> tool -> assistant(final)`
- `trace.json`: status=success, tool_rounds_used=1, llm_call_count=2
- `final_answer.md`: exists and contains final answer
- All other expected output files present (tool_messages.json, runtime_log.jsonl, etc.)

## Self-Review

**What was done:**
1. Extracted the while-loop body from `run_agent()` (formerly lines 179-261) into a new `_run_single_turn()` function placed between `_fixture_tool_messages()` and `run_agent()`.
2. Refactored `run_agent()` to initialize `messages` with only the system message, then call `_run_single_turn()` which appends the HumanMessage internally.
3. Added `raise_on_error: bool = True` as a keyword-only parameter to both `_run_single_turn()` and `run_agent()` (not yet functional in Task 1, passed through).
4. Cleaned up: removed unused `execute_tool_calls` import from `run_agent()`'s integrated branch (now handled via local import inside `_run_single_turn()`).
5. Behavior is identical -- all output files and message sequences match the original.

**Concerns / things to watch:**
- None. Pure refactoring with identical behavior verified by the backward compat test.
- For later tasks: `_run_single_turn()` will be called with `turn_index > 1` in multi-turn scenarios. The `turn_index` parameter is accepted but `turn["turn_index"]` currently uses `llm_calls` (which resets per-turn in the current loop). This will need alignment in a later task.
- The `raise_on_error` parameter is accepted but not yet wired into error handling -- that's by design per the brief.
