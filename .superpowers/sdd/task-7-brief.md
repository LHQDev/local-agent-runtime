### Task 7: 端到端回归测试

- [ ] **Step 1: 全部现有输入文件回归**

```bash
cd D:/git/lhq_agent/code
python run_full_demo.py --input ../data/runtime_input.json --tools_config ../configs/tools.yaml --memory_config ../configs/memory.yaml --model_config ../configs/model.yaml --llm_mode mock --outdir ../outputs/full_demo_regression
python b1_agent_runtime.py --input ../data/b1_fixtures/b1_fixture_input.json --outdir ../outputs/B1_fixture_regression
```

Expected: 两个都正常完成，产物与之前一致。

- [ ] **Step 2: 检查 git diff 范围**

```bash
cd D:/git/lhq_agent
git diff --stat master
```

Expected: 只有 `code/b1_agent_runtime.py`, `code/b1_batch.py`, `code/b1_compression.py`, `prompts/brief_agent.txt`, `data/b1_adv_*.json`。**不应出现** `code/b3_tool_layer.py`, `code/b4_local_agent_llm.py`, `code/b5_memory.py`, `code/common/`, `configs/`。

- [ ] **Step 3: Commit final**

```bash
cd D:/git/lhq_agent
git add -A
git commit -m "[B1] test: end-to-end regression tests pass for all 5 advanced features"
```