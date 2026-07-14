# local-agent-runtime

本项目是实训 B 方向的本地 AI Agent 系统。系统围绕“用户输入、工具调用、模型决策、记忆检索、运行时编排和 Web 演示”构建，使用 Python 实现 B1 到 B5 五个模块，并提供命令行和 WebUI 两种演示方式。

仓库不包含大模型权重和运行输出。模型、输出目录和前端依赖已通过 `.gitignore` 排除。

---

## 1. 项目概述

### 1.1 项目名称

`local-agent-runtime`

### 1.2 项目目标

本项目目标是实现一个可本地运行、可追踪、可扩展的 AI Agent 框架。系统能够读取用户任务，加载系统提示词和记忆文档，生成工具 schema，调用本地 LLM 生成标准 AIMessage，并在需要工具时执行本地 Skill，最终输出可复现的 `messages.json`、`trace.json` 和 `final_answer.md`。

项目核心能力包括：

- 本地 Skill 工具函数独立运行。
- 工具 schema 生成、参数校验、工具调用执行和 ToolMessage 封装。
- 本地 LLM 或 mock 模式生成标准 AIMessage。
- 记忆文档加载、关键词检索、向量检索、保存和压缩。
- Agent Runtime 编排多轮对话、工具循环、断点续跑、历史压缩、Prompt 切换和批量任务。
- WebUI 展示 B1、B2、B3/B5、B4 和完整系统演示流程。

### 1.3 当前完成情况

| 类型 | 完成情况 |
|---|---|
| 基础要求 | 已完成 B1、B2、B3、B4、B5 的独立命令行入口和端到端联调。 |
| 进阶要求 | 支持多轮对话、断点续跑、历史压缩、Prompt 动态切换、批量任务、工具缓存、参数恢复、schema 对比、记忆检索与保存。 |
| 支持的主要任务类型 | 本地文件阅读、表格分析、文件搜索、格式转换、文档读取、受限 Python 执行、联网搜索 mock/真实模式、Agent 工具调用问答。 |
| 当前限制 | 真实模型模式依赖本地 Qwen3.5-4B 路径；Web 搜索受网络影响；WebUI 中部分场景为固定课堂演示样例；`outputs/` 不随仓库提交。 |

---

## 2. 整体流程与模块结构

### 2.1 模块边界

| 模块 / 阶段 | 入口文件 / 入口函数 | 主要职责 | 输入 | 输出 |
|---|---|---|---|---|
| B1: Agent Runtime 编排模块 | `code/b1_agent_runtime.py` / `run_agent` | 读取 runtime input，组织 messages，调用 B5/B3/B4，执行 Agent loop，保存 trace、messages、final answer、checkpoint。 | `runtime_input.json`、tools/memory/model 配置、prompt 文件。 | `messages.json`、`trace.json`、`final_answer.md`、`tool_messages.json`、`checkpoint.json`。 |
| B2: Skill 工具函数模块 | `code/b2_run_skill.py` / `run_skill` | 独立运行本地工具函数，统一返回 SkillResult。 | Skill 名称和对应 JSON 输入。 | `*_result.json`、`skill_run_log.jsonl`。 |
| B3: 说明生成与工具调用模块 | `code/b3_tool_layer.py` / `get_tools_schema`、`execute_tool_calls` | 从配置和函数签名生成 tools schema，校验并执行 tool calls，封装 ToolMessage。 | `configs/tools.yaml`、AIMessage/tool_calls JSON。 | `tools_schema.json`、`tool_messages.json`、`tool_call_log.jsonl`、统计文件。 |
| B4: Agent LLM 决策模块 | `code/b4_local_agent_llm.py` / `generate_ai_message` | 根据 messages 和 tools schema 生成标准 AIMessage；支持 mock、prompt_json、本地模型、schema passing 对比和 plan-and-execute。 | `messages.json`、`tools_schema.json`、`model.yaml`。 | `ai_message.json`、`raw_model_output.json`、`llm_run_log.jsonl`、plan 产物。 |
| B5: 记忆文档存储与查找模块 | `code/b5_memory.py` / `load_memory`、`save_memory` | 加载全局/会话记忆，支持关键词检索、向量检索、记忆保存和 LLM 压缩。 | `memory.yaml`、memory id、query、messages/trace/final answer。 | `selected_memory.json`、`saved_memory.json`、memory markdown 文档、memory index。 |
| 批量任务 | `code/b1_batch.py` / `run_batch` | 使用线程池并发调度多个 B1 conversation，并对本地 B4 推理加锁。 | JSON 数组形式的 batch input。 | `batch_results.json` 和每个子任务独立输出目录。 |
| Web 演示 | `code/*webui_server.py` | 托管静态前端，提供 API 调用对应模块。 | 浏览器请求、JSON 参数。 | Web 页面、API JSON、模块运行产物。 |
| 完整演示 | `code/run_full_demo.py` | 一键调用 B1 跑完整 Agent，生成汇总报告。 | 完整 runtime input 和配置文件。 | `demo_report.md` 及 B1 全部产物。 |

### 2.2 系统架构图

```text
用户输入
  |
  v
B1 Agent Runtime
  |-- 读取 SystemPrompt
  |-- 调用 B5 加载 memory，并拼接到 SystemMessage
  |-- 调用 B3 生成 tools_schema
  |
  v
B4 Agent LLM 决策模块
  |
  |-- 如果 AIMessage.tool_calls 为空:
  |      输出 final_answer
  |
  |-- 如果 AIMessage.tool_calls 非空:
         B1 调用 B3 execute_tool_calls
           |
           v
         B3 间接调用 B2 Skill
           |
           v
         ToolMessage 追加回 messages
           |
           v
         再次交给 B4 推理

任务完成后:
  B1 写 messages.json / trace.json / final_answer.md
  B1 可调用 B5 保存 conversation/global memory
```

### 2.3 一次完整任务流程

1. 用户通过 JSON 输入或 WebUI 提供任务，例如“阅读 `docs/weekend_trip_plan.txt` 并总结三条要点”。
2. B1 读取 `runtime_input.json`、`local_tool_agent.txt`、`configs/tools.yaml`、`configs/memory.yaml` 和 `configs/model.yaml`。
3. B5 根据 `selected_memory_ids`、`use_global_memory` 或检索模式返回记忆文档，B1 将其格式化后拼入 SystemMessage。
4. B3 根据 `tools.yaml` 生成当前 toolset 的 `tools_schema.json`。
5. B1 将 SystemMessage、UserMessage、历史 messages 和 tools schema 交给 B4。
6. B4 生成 AIMessage。如果需要工具，AIMessage 中包含 `tool_calls`；否则直接返回最终回答。
7. B1 将 tool_calls 交给 B3。B3 校验参数、执行 B2 Skill，并把 SkillResult 封装为 ToolMessage。
8. B1 把 ToolMessage 追加到 messages 后再次调用 B4，直到得到最终回答或达到 `max_turns`。
9. B1 保存 `messages.json`、`trace.json`、`tool_messages.json`、`final_answer.md`。如启用 `save_memory`，再调用 B5 保存新的记忆文档。

---

## 3. 模型、数据集与外部资源

### 3.1 模型说明

| 项目 | 内容 |
|---|---|
| 使用模型 | Qwen3.5-4B，本地 transformers 推理。 |
| 模型来源 | 课程服务器或本地预置模型目录。仓库不上传模型权重。 |
| 项目内相对路径 | 由 `configs/model.yaml` 的 `model.model_name_or_path` 和 `tokenizer_name_or_path` 指定。 |
| 是否需要 GPU | `prompt_json` 真实模型模式建议 GPU；`mock` 模式不需要 GPU。 |
| 是否需要联网运行 | 主流程不需要联网；首次准备模型或 Web 搜索真实模式可能需要联网。 |

默认配置示例：

```yaml
model:
  model_name_or_path: /root/siton-tmp/assignment_B/Qwen3.5-4B
  tokenizer_name_or_path: /root/siton-tmp/assignment_B/Qwen3.5-4B
  local_files_only: true
```

B5 向量检索默认配置：

```yaml
vector_retrieval:
  backend: fastembed
  model_name_or_path: BAAI/bge-small-zh-v1.5
  cache_dir: ../models/embedding_models/fast-bge-small-zh-v1.5
```

### 3.2 数据集 / 示例数据说明

| 数据或文件 | 用途 | 来源 | 项目内相对路径 |
|---|---|---|---|
| 周末出游计划 | B1 文件阅读、多轮对话、历史压缩和 Prompt 切换演示。 | 项目自带样例。 | `data/docs/weekend_trip_plan.txt` |
| 出游预算笔记 | B1/B3 本地搜索演示。 | 项目自带样例。 | `data/docs/trip_budget_notes.txt` |
| Agent 工具调用文档 | B2/B3/B4 工具调用样例。 | 项目自带样例。 | `data/docs/*.txt`、`data/docs/*.md` |
| 工具输入样例 | B2 每个 Skill 的正常和异常样例。 | 项目自带样例。 | `data/tool_inputs/*.json` |
| 消息样例 | B3/B4 的 AIMessage、ToolMessage、评测样例。 | 项目自带样例。 | `data/messages/*.json` |
| 记忆样例 | B5 全局记忆和会话记忆。 | 项目自带样例。 | `memory/`、`memory_keyword_football/` |
| 文档读取样例 | PDF/DOCX/PPTX 文档读取演示。 | 项目自带样例。 | `data/documents/` |

---

## 4. 环境安装

### 4.1 运行环境

| 项目 | 要求 |
|---|---|
| Python 版本 | Python 3.10 |
| 操作系统 / 服务器环境 | Linux 服务器或 Windows 本地均可；课堂服务器建议 `conda activate lhq_env`。 |
| GPU 要求 | mock 模式不需要 GPU；真实模型推理建议 GPU。 |
| 主要依赖 | `torch`、`transformers`、`accelerate`、`PyYAML`、`jieba`、`fastembed`、`onnxruntime`、`PyMuPDF` 等。 |
| 前端依赖 | B1 WebUI 源码使用 React + Vite；仓库保留 `webui_b1/dist`，服务器无 Node.js 时也可直接托管。 |

### 4.2 安装步骤

```bash
conda create -n lhq_env python=3.10 -y
conda activate lhq_env
export PYTHONNOUSERSITE=1
pip install -r requirements.txt
```

如果要重新构建 B1 前端：

```bash
cd webui_b1
npm install
npm run build
```

常见问题：

- `ModuleNotFoundError: jieba`：未进入正确 conda 环境或依赖未安装。
- 模型路径不存在：检查 `configs/model.yaml` 中的 Qwen 模型路径。
- 服务器无网：使用已下载模型和 `mock` 模式；前端使用已提交的 `webui_b1/dist`。
- GPU 显存不足：可先使用 `--llm_mode mock` 验证模块链路。

---

## 5. 输入文件与配置文件说明

### 5.1 主要配置文件

| 配置文件 | 作用 | 需要修改的字段 |
|---|---|---|
| `configs/tools.yaml` | 定义工具集、Skill 模块路径、函数名、参数 schema 和返回说明。 | `default_toolset`、`toolsets`、`tools.*`。 |
| `configs/model.yaml` | 定义 B4 本地模型、生成参数、上下文阈值和输出保存策略。 | `model_name_or_path`、`tokenizer_name_or_path`、`context.max_input_tokens`。 |
| `configs/memory.yaml` | 定义 B5 记忆根目录、索引文件、向量检索和压缩策略。 | `memory.root_dir`、`vector_retrieval.cache_dir`、`compression.*`。 |
| `configs/expert_models.yaml` | B4 Plan-and-Execute 的专家模型配置。 | 专家模型 ID、路径、任务匹配字段。 |
| `prompts/local_tool_agent.txt` | 默认本地工具 Agent 系统提示词。 | 工具调用规则、回答风格。 |
| `prompts/brief_agent.txt` | Prompt 切换演示使用的简洁回答模板。 | 简洁回答策略。 |

### 5.2 主要输入文件

| 输入文件 | 用途 | 适用场景 |
|---|---|---|
| `data/runtime_input.json` | B1 单任务完整运行样例，读取周末出游计划并保存记忆。 | 完整系统 / B1 演示 |
| `data/b1_adv_multi_turn.json` | B1 多轮对话、断点续跑样例。 | B1 进阶演示 |
| `data/b1_adv_prompt_switch.json` | B1 Prompt 动态切换样例。 | B1 进阶演示 |
| `data/b1_adv_batch_input.json` | B1 批量任务输入数组。 | B1 批量演示 |
| `data/b1_fixtures/b1_fixture_input.json` | B1 fixture 模式固定样例，不依赖真实模型。 | B1 离线验收 |
| `data/tool_inputs/*.json` | B2 各 Skill 正常和异常输入。 | B2 模块演示 |
| `data/messages/*.json` | B3/B4 工具调用、schema、评测消息样例。 | B3/B4 模块演示 |
| `data/runtime_input_b5_keyword_memory.json` | B5 关键词检索记忆接入 B1 的样例。 | B5/B1 联调 |
| `data/runtime_input_b5_auto_memory.json` | B5 向量检索记忆接入 B1 的样例。 | B5/B1 联调 |

---

## 6. 完整流程 Demo 运行

所有命令默认从 `code/` 目录执行：

```bash
cd code
conda activate lhq_env
```

### 6.1 Demo 样例说明

| Demo | 输入文件 / 输入内容 | 演示目的 |
|---|---|---|
| B1 单任务 Agent Loop | `data/runtime_input.json` | 验证 B1 调 B5/B3/B4/B2，生成完整 messages 和 trace。 |
| B1 多轮对话 | `data/b1_adv_multi_turn.json` | 验证同一 messages 上下文连续追加用户轮次。 |
| B1 断点续跑 | `data/b1_adv_multi_turn.json` + `resume=true` | 验证 checkpoint 保存和恢复。 |
| B1 批量任务 | `data/b1_adv_batch_input.json` | 验证线程池批量调度多个 conversation。 |
| B1 历史压缩 | WebUI 自动生成低上下文配置 | 验证 `compress_events` 和系统提示词摘要。 |
| B1 Prompt 切换 | `data/b1_adv_prompt_switch.json` | 验证指定轮次后替换 SystemPrompt。 |
| 完整一键演示 | `data/runtime_input.json` | 生成 `demo_report.md` 汇总完整系统证据。 |

### 6.2 运行命令

B2 Skill 独立演示：

```bash
python b2_run_skill.py --skill calculator --input ../data/tool_inputs/tool_input_calculator.json --outdir ../outputs/B2_skills
python b2_run_skill.py --skill file_reader --input ../data/tool_inputs/tool_input_file_reader.json --outdir ../outputs/B2_skills
python b2_run_skill.py --skill local_file_search --input ../data/tool_inputs/tool_input_file_search.json --outdir ../outputs/B2_skills
python b2_run_skill.py --skill table_analyzer --input ../data/tool_inputs/tool_input_table_analyzer.json --outdir ../outputs/B2_skills
python b2_run_skill.py --skill format_converter --input ../data/tool_inputs/tool_input_format_converter.json --outdir ../outputs/B2_skills
```

B3 生成 schema 和执行工具：

```bash
python b3_tool_layer.py --tools_config ../configs/tools.yaml --toolset basic_tools --export_schema --outdir ../outputs/B3_tools
python b3_tool_layer.py --tools_config ../configs/tools.yaml --toolset basic_tools --tool_calls ../data/messages/ai_message_with_tool_calls.json --execute --outdir ../outputs/B3_tools
```

B4 生成 AIMessage：

```bash
python b4_local_agent_llm.py --model_config ../configs/model.yaml --messages ../data/messages/messages_with_tool.json --tools_schema ../data/messages/tools_schema_basic.json --mode mock --outdir ../outputs/B4_llm
```

B5 加载记忆：

```bash
python b5_memory.py --config ../configs/memory.yaml --select_memory_ids mem_conversation_conv_000 --use_global_memory true --query "周末出游预算" --outdir ../outputs/B5_memory
```

B5 关键词检索：

```bash
python b5_memory.py --config ../configs/memory.yaml --retrieval_mode keyword --query "周末出游预算" --top_k 2 --use_global_memory true --outdir ../outputs/B5_memory_keyword
```

B1 单任务完整运行：

```bash
python b1_agent_runtime.py \
  --input ../data/runtime_input.json \
  --tools_config ../configs/tools.yaml \
  --memory_config ../configs/memory.yaml \
  --model_config ../configs/model.yaml \
  --llm_mode mock \
  --outdir ../outputs/B1_runtime
```

B1 多轮对话：

```bash
python b1_agent_runtime.py \
  --input ../data/b1_adv_multi_turn.json \
  --tools_config ../configs/tools.yaml \
  --memory_config ../configs/memory.yaml \
  --model_config ../configs/model.yaml \
  --llm_mode prompt_json \
  --outdir ../outputs/B1_backend_multi_turn
```

B1 Prompt 切换：

```bash
python b1_agent_runtime.py \
  --input ../data/b1_adv_prompt_switch.json \
  --tools_config ../configs/tools.yaml \
  --memory_config ../configs/memory.yaml \
  --model_config ../configs/model.yaml \
  --llm_mode prompt_json \
  --outdir ../outputs/B1_backend_prompt_switch
```

B1 批量任务：

```bash
python b1_agent_runtime.py \
  --batch ../data/b1_adv_batch_input.json \
  --tools_config ../configs/tools.yaml \
  --memory_config ../configs/memory.yaml \
  --model_config ../configs/model.yaml \
  --llm_mode mock \
  --max_workers 2 \
  --outdir ../outputs/B1_batch
```

完整一键演示：

```bash
python run_full_demo.py \
  --input ../data/runtime_input.json \
  --tools_config ../configs/tools.yaml \
  --memory_config ../configs/memory.yaml \
  --model_config ../configs/model.yaml \
  --llm_mode mock \
  --outdir ../outputs/full_demo
```

B1 WebUI：

```bash
cd ..
python code/b1_webui_server.py --host 0.0.0.0 --port 18088
```

浏览器访问：

```text
http://服务器IP:18088/
```

### 6.3 关键参数说明

| 参数 | 说明 |
|---|---|
| `--input` | 单个 B1 runtime 输入文件。 |
| `--batch` | 批量任务 JSON 数组输入文件。 |
| `--tools_config` | B3 工具配置文件，通常为 `configs/tools.yaml`。 |
| `--memory_config` | B5 记忆配置文件，通常为 `configs/memory.yaml`。 |
| `--model_config` | B4 模型配置文件，通常为 `configs/model.yaml`。 |
| `--llm_mode` | `mock` 不加载真实模型；`prompt_json` 调用本地模型。 |
| `--outdir` | 输出目录，保存 trace、messages、final answer 等产物。 |
| `--max_workers` | B1 批量任务线程池大小。 |
| `toolset` | runtime input 中指定的工具集，如 `basic_tools` 或 `extended_tools`。 |
| `max_turns` | 单个任务中最大工具调用轮次，用于避免工具循环无限运行。 |
| `save_memory` | `none`、`conversation` 或 `global`，控制任务结束后是否写回 B5 记忆。 |

### 6.4 运行成功的判断方式

- 终端无 `fatal` 报错，并打印主要结果文件路径。
- B1 输出目录中存在 `trace.json`、`messages.json`、`final_answer.md`。
- `trace.json.status` 为 `success`，或在异常样例中能看到结构化错误。
- 工具调用样例中 `tool_messages.json` 有对应 ToolMessage。
- 批量任务中 `batch_results.json.total` 等于输入任务数。
- 历史压缩样例中 `trace.compress_events` 非空，且 `messages.json` 的 SystemMessage 包含历史摘要。
- Prompt 切换样例中 `trace.prompt_switch_events` 记录切换轮次。

---

## 7. 输出文件与结果说明

### 7.1 主要输出文件

| 输出文件 | 生成模块 / 阶段 | 格式 | 说明 |
|---|---|---|---|
| `*_result.json` | B2 | JSON | 单个 Skill 的 SkillResult，包含输入、输出、错误和耗时。 |
| `skill_run_log.jsonl` | B2 | JSONL | Skill 运行历史。 |
| `tools_schema.json` | B3 | JSON | 当前 toolset 可提供给模型的工具 schema。 |
| `tool_schema_audit.json` | B3 | JSON | schema 与真实函数签名的差异检查。 |
| `tool_messages.json` | B3/B1 | JSON | 工具执行结果封装成的 ToolMessage 列表。 |
| `tool_call_log.jsonl` | B3 | JSONL | 每次工具调用的参数、结果、缓存和恢复信息。 |
| `ai_message.json` | B4 | JSON | B4 返回给 B1 的标准 AIMessage。 |
| `raw_model_output.json` | B4 | JSON | 原始模型输出、解析结果、schema metadata 和错误信息。 |
| `llm_run_log.jsonl` | B4 | JSONL | LLM 调用日志。 |
| `selected_memory.json` | B5 | JSON | B5 加载或检索出的 memory 文档列表。 |
| `saved_memory.json` | B5 | JSON | 保存 memory 的结果和索引更新信息。 |
| `messages.json` | B1 | JSON | 当前任务最终对话消息链。 |
| `trace.json` | B1 | JSON | B1 运行轨迹，包含状态、LLM 调用次数、工具轮次、turns、压缩和 Prompt 切换事件。 |
| `final_answer.md` | B1 | Markdown | 最终回答文本。 |
| `checkpoint.json` | B1 | JSON | 中断时保存的恢复状态，正常完成后会删除。 |
| `batch_results.json` | B1 batch | JSON | 批量任务总数、成功数、失败数和每个子任务输出目录。 |
| `demo_report.md` | 完整演示 | Markdown | 汇总完整 Agent 运行结果和输出文件列表。 |

### 7.2 结果查看建议

课堂或提交验收时建议优先查看：

1. `outputs/B1_runtime/trace.json`：证明 B1 调用了 B3/B4/B5，并记录状态。
2. `outputs/B1_runtime/messages.json`：证明消息链中包含 System/User/Assistant/Tool。
3. `outputs/B1_runtime/tool_messages.json`：证明工具真实执行并返回结构化结果。
4. `outputs/B1_runtime/final_answer.md`：证明最终答案生成。
5. `outputs/B1_batch/batch_results.json`：证明批量任务调度。
6. WebUI 页面：用于课堂演示流程，不作为唯一验收依据。

`messages.json` 和 `trace.json` 的区别：

- `messages.json` 是模型看到和生成的对话上下文，重点是消息内容。
- `trace.json` 是运行时审计日志，重点是状态、轮次、耗时、工具调用、错误、压缩和 Prompt 切换事件。

---

## 8. 协作实现说明

团队按 B1 到 B5 划分模块边界，并通过统一 JSON 格式降低联调成本。

- B2 输出统一 SkillResult，避免每个工具单独设计返回格式。
- B3 将 SkillResult 包装成 ToolMessage，使 B1 和 B4 只依赖标准消息协议。
- B4 只负责生成 AIMessage，不直接执行工具，避免模型决策和工具执行耦合。
- B5 只负责 memory 加载和保存，B1 将 memory 内容拼接到 SystemPrompt 中使用。
- B1 是总控模块，负责读取配置、维护 messages、控制工具循环、保存 checkpoint 和汇总产物。
- WebUI 使用 Python 标准库 HTTP server 提供 API 和静态文件托管，服务器无外网时也能运行已打包前端。

主要公共数据格式：

- `AIMessage`: `{"role": "assistant", "content": "...", "tool_calls": [...]}`
- `ToolMessage`: `{"role": "tool", "tool_call_id": "...", "name": "...", "content": "...", "status": "..."}`
- `SkillResult`: `{"skill_name": "...", "status": "success/error", "input": {...}, "output": {...}, "error": null, "latency_ms": ...}`

---

## 9. 已知问题与改进方向

| 问题 | 当前原因 | 可能改进 |
|---|---|---|
| 真实模型模式依赖本地模型路径 | 模型权重较大，不适合上传 GitHub。 | 在 README 中说明模型下载或服务器路径，增加自动路径检查脚本。 |
| Web 搜索真实模式不稳定 | 依赖外部网络和搜索站点响应。 | 保留 `mock_results`，或接入稳定搜索 API。 |
| B1 WebUI 的 Prompt 切换场景较固定 | Web 演示为课堂验收设计，默认切到 `brief_agent.txt`。 | 增加前端可编辑 prompt switch 配置并传给后端。 |
| 历史压缩在用户轮次入口判断 | 当前压缩主要控制多轮上下文，不在每次工具返回后立即压缩。 | 在 B4 每次调用前统一封装压缩检查。 |
| B5 LLM 压缩可能受生成质量影响 | 本地模型生成摘要可能超出长度预算或格式不稳定。 | 增加更严格提示词、规则兜底或后处理截断策略。 |
| Python sandbox 不是完整安全沙箱 | 仅做 AST 检查、子进程和超时限制。 | 使用容器、系统权限隔离或更严格的执行环境。 |

---

## 10. 仓库提交说明

本仓库用于代码提交，不上传模型权重、运行输出和前端依赖目录。

已忽略：

```gitignore
models/*
outputs/
node_modules/
**/node_modules/
__pycache__/
*.py[cod]
```

保留：

- `models/.gitkeep`：保留模型目录占位。
- `webui_b1/dist/`：保留已构建前端，便于无 Node.js 的服务器直接运行 WebUI。
- `data/` 中的轻量样例：用于复现实训 Demo。
