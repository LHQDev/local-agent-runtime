本轮任务围绕 B5 Memory System 的长度管理与摘要压缩进行实现。系统首先读取 memory.yaml 中的 compression 配置，并判断本轮将要保存的 memory 文档是否超过 max_doc_chars 阈值。如果文档较短，则保持原始 Final Answer、Messages 和 Trace 的完整保存方式；如果文档过长，则进入自动压缩流程。

实现上的核心结论是：memory 压缩不应该只是粗暴截断，而应该把最终回答、对话消息和运行轨迹分别处理。最终回答需要保留结论、实现内容、关键参数和后续建议；messages 需要保留 system、user、assistant、tool 等关键角色的核心内容；trace 需要保留 conversation_id、status、tool_rounds_used、llm_call_count、warnings 和 error 等字段。

因此，当前 B5 的第 2 个拓展点计划采用 auto 模式：优先调用本地 LLM 生成结构化 JSON 摘要，如果 LLM 调用失败、输出无法解析或者模型不可用，则自动回退到规则式摘要。这样既可以展示 LLM 摘要效果，又可以保证保存 memory 的主流程不会因为摘要失败而中断。

具体来说，LLM 摘要会输出 answer_summary、key_facts、message_summary、trace_summary 和 open_issues 五个字段。answer_summary 用于保存最终回答的核心结论，key_facts 用于保存关键事实，message_summary 用于保存对话过程摘要，trace_summary 用于保存运行状态和工具调用摘要，open_issues 用于保存错误、风险和待处理问题。

本轮测试需要验证三件事。第一，长 memory 能够触发压缩，并在 saved_memory.json 中写入 compressed=true 和 compression_report。第二，压缩后的 markdown 文档仍然可以被 load_memory 读取，并且不会因为 max_memory_chars 限制而丢失核心信息。第三，keyword 和 vector 两种检索模式不受压缩逻辑影响，仍然可以基于 memory_index.json 和 memory 文档内容正常工作。

后续建议包括：如果压缩后的 memory 仍然过长，可以继续降低 max_answer_chars 或 max_messages；如果 LLM 摘要质量不稳定，可以优化 prompt，要求模型严格输出 JSON；如果在全系统运行中 Agent 模型已经常驻内存，可以复用 B4 的模型缓存，避免重复加载 Qwen。