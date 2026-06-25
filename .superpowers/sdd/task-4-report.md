# Task 4 Report: Batch Task Runner

## Status: DONE

## Commit

- **Hash:** dd66654
- **Message:** [B1] feat(adv3): batch task runner with parallel execution and B4 lock

## Files Changed

| File | Action |
|------|--------|
| `code/b1_batch.py` | Created - batch runner module with thread-safe parallel execution |
| `code/b1_agent_runtime.py` | Modified - added `--batch` and `--max_workers` CLI args, batch mode branch in `main()` |
| `data/b1_adv_batch_input.json` | Created - sample batch input with 3 tasks |

## Test Results

### Test 1: Normal batch mode (max_workers=2)
- **Command:** `python b1_agent_runtime.py --batch ../data/b1_adv_batch_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --max_workers 2 --outdir ../outputs/B1_batch_test`
- **Result:** PASS
- **Output:** `batch_results.json` with `total=3, success=3, error=0`
- Each task created its own subdirectory (`batch_001/`, `batch_002/`, `batch_003/`) with full turn artifacts.

### Test 2: Error isolation
- **Command:** `python b1_agent_runtime.py --batch ../outputs/B1_batch_error_test/batch_input.json ... --outdir ../outputs/B1_batch_error_test`
- **Result:** PASS
- **Output:** `batch_results.json` with `total=2, success=1, error=1`
- `bad_001` (nonexistent toolset): status=error, error message "toolset does not exist: nonexistent_toolset"
- `good_001` (basic_tools): status=success, final answer generated correctly
- Error in one task does not affect other tasks (error isolation confirmed).

## Implementation Notes

1. **B4 Thread Safety:** The `generate_ai_message` function is patched at module import time with a global lock (`_B4_LOCK`) to serialize LLM calls across threads. This prevents race conditions where per-thread monkey-patching could cause deadlocks.

2. **Path Resolution:** `_run_single_task` resolves `system_prompt_path` relative to the batch input file location before passing it to `run_agent`, ensuring relative paths in batch input files work correctly.

3. **Result Sorting:** Results are sorted by their original order in the batch input array, regardless of completion order.

## Concerns

- The `now_iso` import from `common.logging_utils` is present but not actively used in the current implementation. It is retained per the requirements spec for potential future use.
