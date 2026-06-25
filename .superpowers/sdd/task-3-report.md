# Task 3: 阶段二 —— 断点续跑 — Report

**Status:** COMPLETED

**Commit:** `5760621` — `[B1] feat(adv2): checkpoint/resume for multi-turn conversations`

**File modified:** `D:\git\lhq_agent\code\b1_agent_runtime.py` (110 insertions, 7 deletions)

---

## Changes made

### 1. Checkpoint helper functions (inserted after `_default_llm_mode()`)

- `_checkpoint_path(output_dir)` — returns `output_dir / "checkpoint.json"`
- `_save_checkpoint(...)` — serializes full agent state (messages, tool_rounds, llm_calls, turn_index, tools_schema, selected_memory, runtime_input) with `conversation_id`, `execution_mode`, and `saved_at` timestamp
- `_load_checkpoint(output_dir)` — loads and validates required keys, returns `None` if missing/corrupt
- `_remove_checkpoint(output_dir)` — deletes checkpoint file

### 2. `resume` field validation (in `_validate_runtime_input()`)

- Added `payload.setdefault("resume", False)` with boolean type check

### 3. Checkpoint/resume in `_run_conversation_loop()`

- **Startup:** If `runtime["resume"]` or `runtime["cli_mode"]`, loads checkpoint. In CLI mode without explicit resume, asks user interactively ("检测到上次存档，是否从中恢复？(y/n):"). On resume, restores messages, counters, tools_schema, selected_memory, execution_mode; rebuilds turn_inputs skipping completed turns.
- **Before each turn:** Saves checkpoint (integrated mode only) so crash mid-turn loses at most one turn.
- **After all turns:** Removes checkpoint file.

### 4. Turn consumption fix

- Changed `turn_inputs.pop(0)` from early-peek to pop-after-success (moved after error check), preventing the turn from being consumed if it fails.

---

## Test results

### Test 1: Backward compatibility (single-turn, no resume)

```
python b1_agent_runtime.py --input ../data/runtime_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_cp_compat
```

**Result:** Normal completion. No checkpoint.json generated. PASS.

### Test 2: Multi-turn checkpoint

```
python b1_agent_runtime.py --input ../data/b1_adv_multi_turn.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/B1_cp_test
```

**Result:** Normal completion. Checkpoint saved before each of 3 turns, removed after all turns complete. No residual checkpoint.json. PASS.

### Test 3: Resume from checkpoint

Created simulated checkpoint (turn_index=2, llm_calls=1) to mimic crash after turn 1. Re-ran with `"resume": true` added to input.

**Result:** Loaded checkpoint from turn 2, executed only turns 2 and 3. Only `turn_2/` and `turn_3/` output directories created. No residual checkpoint.json. PASS.

---

## Concerns

- The `turns` list in the final trace only includes newly executed sub-turns (not restored from checkpoint). The `total_turns` counter correctly reflects all turns including restored ones via `turn_index - 1`.
- Checkpoint is only supported in `integrated` mode (not `fixture`), as specified in the brief.
- Single-turn mode does not create checkpoints (intentional — backward compatibility).
